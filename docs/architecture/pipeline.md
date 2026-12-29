# From download to pack

## Synopsis

A run takes each download that **Prepare** listed, unpacks it, puts it in shape, moves
it into a library, records it, and deletes the download. No other part of the tool
deletes files without asking about each file, so the rules for a run are strict: nothing
is deleted before its content is safe, and a stopped run is tidied up by itself.

| Section | |
|---|---|
| [The processing workflow](#the-processing-workflow) | Prepare and Run |
| [Extraction, nested archives and compaction](#extraction-nested-archives-and-compaction) | The steps between an archive and a pack, and their order |
| [Partial extraction](#partial-extraction) | What happens to a damaged archive |
| [Categorization](#categorization) | Where a pack goes, and why nothing guesses |
| [Pack sets](#pack-sets) | One pack from several downloads |
| [Free space guard](#free-space-guard) | How room is counted before anything is written |
| [Collision avoidance](#collision-avoidance) | Two packs that want one folder |
| [Content signatures](#content-signatures) | How a download that is already there is recognized |
| [Change journal and stopped runs](#change-journal-and-stopped-runs) | What a restart finds, and what it does |
| [Source deletion](#source-deletion) | When a download goes |
| [Where the code is](#where-the-code-is) | The modules |

## The processing workflow

**Prepare** reads the download folder and writes a plan. The plan shows what each
download will become, and lets an admin set the name, the category, the library and the
tags. Prepare changes nothing in the download folder, except a name that cannot be read.

**Run** first makes the plan again, because files may have changed since Prepare, and
then works on one download after the other. A run takes only downloads that Prepare
listed. A failure ends the work on that download and never the run.

**There is no undo.** A page that asked for approval after the run was tried, and people
approved every time without looking. The decisions are made in Prepare instead, where
the names of all downloads are side by side.

**What an admin typed is kept until the download is gone.** The choices are small files
in the app data, named after the downloads. The choices survive a restart, and a command
in a terminal follows the same choices. Prepare forgets the choices of a download that
is no longer there. If the whole download folder is empty and not mounted, Prepare
forgets nothing.

## Extraction, nested archives and compaction

Each run has a folder of its own in the unpacking folder, and each download has a folder
inside the run's folder. The run removes only what it made, since other programs may use
the same share.

The order of the steps is fixed, and each step has its place for a reason:

1. Unpack.
2. Make everything writable. An archive can hold a folder that forbids deleting.
3. Remove every link, before any step can follow one out of the folder.
4. Read the names that are not valid UTF-8.
5. Remove what a Mac leaves behind, and the junk that the settings name. Such files must
   go before the archives are unpacked, because some of them have the name of an
   archive.
6. Unpack the archives inside, each into a folder of its own, and repeat until no
   archive is left.
7. Remove needless levels. A folder that holds nothing but another folder is replaced by
   that folder, so `Shrine/Shrine/Shrine` becomes `Shrine`.
8. Give files their right extension, by their content.
9. Give files dated in the future the newest date of the other files. Every program
   would otherwise show the pack as the latest for years.

**Every link goes**, also those that stay inside the pack. Followed later, a link could
bring any file of the server into the library, where every account can download it.

**A Mac's leftovers are known by name and confirmed by content.** Models can have
similar names. A file whose content does not confirm its name is kept.

**The time allowed grows with the size.** A program that takes far longer than the disk
could need is stopped. The page then says *run it again*, which is different from *look
at this archive*.

## Partial extraction

An archive with two damaged files among hundreds still becomes a pack. The pack is
marked as partial, and its page lists what is missing.

- **The list of the archive is compared with the disk, in both directions.** `unrar`
  deletes a damaged file, and `unzip` and `7z` leave it full of noise. A damaged file is
  deleted, because a file full of noise would otherwise become a model with a picture of
  noise.
- **If the tool cannot say what is missing, there is no pack.** There is also no pack if
  the unpacking ran out of time, or if no model survived. A pack that nobody can
  describe is worse than no pack.
- **Joined pieces are never partial.** An error in joined pieces means that the join was
  wrong.

## Categorization

**A pack is one folder at `<library>/<category>/<pack>`**, always two levels deep.
Everything that moves or deletes a pack checks the depth first, since the folder one
level higher is a whole category.

**A pack has one category and any number of tags.** The category is the pack's folder. A
tag is a word in the database and moves nothing. A model of a spaceship from a film
belongs to two or three subjects, but can lie in only one folder.

**The tool never guesses a category.** A pack for which nobody chose a category goes to
`_UNSORTED`. The box on the Importing page offers the categories that exist, and takes a
new name. If the new name differs only in capitals from an existing category, the pack
goes to the existing category.

**The library follows the category**: if all packs of a category are in one library, the
new pack goes there too. Otherwise the default library is offered. If the chosen library
cannot be written, the pack waits. The run does not file the pack in another library,
because a pack cannot be moved between libraries.

## Pack sets

Several downloads can be one pack: the parts of a model, its supports, its pictures. An
admin gives these downloads the same **Pack set** name in Prepare, and the run makes one
pack, with a folder for each archive. A picture with that name becomes the cover, and a
model that came without an archive goes to the top of the pack.

- **The decision is made before the run.** Afterward, the packs lie between all others,
  and their names often share nothing.
- **A set is complete or waits.** If one download of a set cannot be processed, the run
  processes none of the set. A finished pack cannot take in a missing part at the right
  place.
- **A set of one archive waits too**, since the most likely reason is a typing error. A
  set of one archive and a picture does not wait: the picture becomes the cover of an
  ordinary pack.
- **The run uses the same code as merging packs by hand**, so both results are the same
  kind of pack.

## Free space guard

A share can refuse writes long before it is full. Prepare and Run both compare each
download with the free space, and a download that does not fit is held with the name of
the share and the missing amount.

The two places are counted in opposite ways. **The unpacking folder is counted for one
download at a time**, since the space is free again before the next download. **A
library is counted for all together**, since a filed pack stays.

The unpacked size comes from the archive's own list, which is exact. For an archive
without a list, the tool uses measured averages for each format.

## Collision avoidance

**A pack appears in a library whole or not at all.** The pack is copied into a hidden
folder beside its final place, and the folder is renamed when the copy is complete.

**A pack is never mixed into a folder that exists.** The tool checks if the folder
exists, once in Prepare and again right before the move. Prepare also finds two
downloads that would get the same name: the first download keeps the name, and the
second download waits for a new name.

`paths.ensure_within` guards every move and every deletion. The guard refuses a path
outside the share, and also the share itself. The names are made safe earlier, so the
guard should never have anything to refuse. The tool has the guard anyway, because a
single mistake could cost a whole library.

## Content signatures

**A download is compared by what it holds, not by its name.** The database keeps the
size and two checksums of every file in every pack. An archive states the CRC32 checksum
of each of its files, so a download can be compared without being unpacked.

| Result | What happens |
|---|---|
| Every file is in one pack | The run deletes the download, after proof |
| Some model files are in a pack | The download waits. An admin adds the new files to the existing pack, or makes a new pack from the download |
| No model file is in any pack | A new pack |

- **CRC32 finds and never deletes.** Two different files can have the same CRC32. Before
  a download is deleted, the archive is read once more, and each file is compared by
  SHA-256 with a file that is on the disk at that moment.
- **Pictures and documents never make a match.** A maker's logo is in every pack of that
  maker. A model that is already in three packs or more is not counted either: such a
  model is a standard base, or something a distributor adds to everything.
- **Added files never replace anything.** A file whose name is taken gets a number.
- **An archive that a pack was made from is recognized by its own checksum**, also after
  the pack was edited. The checksum of the archive proves nothing about the files in the
  pack today, so only an admin can have such an archive deleted.

## Change journal and stopped runs

A run writes each of its steps into a journal, and each line is on the disk before the
run goes on. If a stop could cost data, the line is written before the step: before a
pack gets its folder in a library, and before a download is deleted. The journal is not
for undoing. The next start of the tool reads the journal, if the run was stopped by a
restart, a crash or a power cut.

The server then tidies up by itself:

- **A pack whose download still exists is taken back.** The half-made folder and the
  pack's row go, and the next run makes the pack again.
- **A pack whose download is gone is finished.** The pack is then the only copy, so the
  tool never takes the pack back. The tool learns this from the journal, and not from
  the summary of the run, which is written at the end and would be missing.
- **The folder goes before the row.** If the folder cannot be removed, the row stays,
  and the tidy-up is tried again. If the row went first, the folder that stayed would
  later be taken for a new pack.

No new run starts while something is left to tidy up, and the page says what and why.
The guard checks a path from the journal like any other path before something is
removed.

## Source deletion

**A run deletes a download as soon as its pack is recorded.** The deletion is written
into the journal first. A stop between recording the pack and deleting the download
leaves a finished pack and a needless download, which harms nobody. If the download went
first, a stop could cost the only copy.

A download can be several files. All files of the download are named in the journal
before the first file goes, so that a tidy-up can remove the rest. Volumes without the
first volume would otherwise stay in the download folder for good.

**What the tool could not use stays** in the download folder, with a **Delete…** button
in Prepare.

## Where the code is

| Module | Holds |
|---|---|
| `planning/dryrun.py` | The plan that Prepare shows and Run makes again |
| `planning/spent_choices.py` | What an admin chose, and when the choice is forgotten |
| `execution/runner.py` | The run |
| `execution/arrivals.py`, `execution/dispatch.py` | The steps, and the unpacking |
| `execution/nested_archives.py`, `macos_metadata.py`, `execution/dos_names.py` | Archives inside, a Mac's leftovers, and old names |
| `execution/categorize.py`, `paths.py` | The move into a library, and the guard |
| `planning/pack_sets.py`, `execution/merge.py` | Pack sets |
| `planning/freespace.py`, `planning/collision.py` | Room and names |
| `execution/content_index.py`, `planning/content_verdict.py`, `execution/containment.py` | Checksums, the comparison and the proof |
| `execution/journal.py`, `execution/cut_off_run.py` | The journal and the tidy-up |
