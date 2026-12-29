# Backups

*Admins only.* Back up two things:

- **Your models** are ordinary files. Back up their folders as you back up your
  other files. The tool does not back up models.
- **The database** holds the rest: accounts, tags, marks, covers, printers and the
  history. The tool backs up the database every day.

> **Do not copy the database file yourself while the tool runs.** Such a copy can
> be incomplete, and you would find out only when you need it. Use the backups on
> **Admin / Database**.

![The Database page: the daily backup, the buttons to back up now, and the list of backups](pictures/backups.webp)

## Library only, or Library and pictures

You can back up the database in two ways:

- **Library only** saves everything the tool knows about your libraries: packs,
  models, tags, marks, favorites and prints. The accounts, the settings and the
  printers are saved too.
- **Library and pictures** saves all of the above, and the small pictures the tool
  made: the thumbnails of the models, the covers of the packs and the pictures of
  the prints. This backup is much larger.

Neither kind of backup saves the files in your libraries, such as the models and
the photos inside your packs.

A **Library only** backup is enough to get your work back. After you restore it, the
tool makes the missing pictures again from the files in your libraries, which may
take a long time. If your print folders are outside your libraries, press **Refresh
print archive** on the **Prints** page to bring back the pictures of the prints.

Choose **Library and pictures** if you want all the pictures back right after a
restore, for example on a new machine.

## The daily backup

**Admin / Database** sets the hour, how many backups are kept, and whether they
include the pictures. The daily backup is **Library only**, unless you check
**Include the pictures**. If nothing has changed since the last backup, no new one
is made.

## Keep a backup somewhere else

If the disk of the server fails, the backups on that disk are lost too. Give the
container a folder on another disk or another machine as **External backups**:
see [Installing](installing.md). The daily backup is then saved there too, with the
pictures, unless you clear **Include the pictures in the external backup**.

If the external folder cannot be used, a warning triangle appears in the top bar,
and the backup on the server is still made.

The tool has no offsite or cloud backups, and there are no plans to support them. To
keep a backup in another place, copy the external folder there with another program.

## Back up now

Under **Back up now**, choose **Library only** or **Library and pictures**, then:

- **Internal** saves a backup in the backup folder.
- **External** saves a backup in the external folder.
- **Export** saves the database on your own computer.

These backups are kept until you delete them.

## Restore a backup

1. In the **Backup list**, press **Restore…** beside the backup.
2. The page compares the backup with the database you have now. Read what will be
   lost.
3. Press **Restore this backup**.

The server restarts, and everyone signs in again with the accounts and passwords
in the backup. The current database is backed up first, so you can take a restore
back.

Models are not touched. If you have added packs since the backup, press **Refresh
library** on the tab of each library to find them again.

## Move to another machine

1. On the old machine, press **Export** with **Library and pictures**.
2. Copy your libraries to the new machine.
3. [Install](installing.md) the tool on the new machine. Use the same container
   paths for the libraries, such as `/libraries/models`.
4. Create an admin account and press **Cancel configuration** in the wizard.
5. On **Admin / Database**, under **Import**, choose the file you exported and
   press **Import a backup…**. Then restore the imported backup.
6. Sign in with your old account.

If a library has another path now, open **Library settings…** on its tab and press
**Set aside**. Then type the new path and press **Use this path**.

## What a backup does not hold

A backup holds no sign-ins and no printer API keys. If you restore a backup on
another machine, type the API key of each printer again.

---

Next page: [Settings](settings.md)
