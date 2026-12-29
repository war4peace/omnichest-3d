# Roadmap

This page lists the features planned for OmniChest 3D. The features to be built first
are under *Next*. The other features are grouped by subject, in no order of importance.
OmniChest 3D is a hobby project, so no feature has a release date.

If you miss a feature here, [suggest the feature](../CONTRIBUTING.md#suggest-a-feature).

## Next

| Feature | Description |
|---|---|
| Pictures of STEP files | Planned for version 0.2.1. The tool will draw thumbnails of `.step` and `.stp` files, and open these files in the 3D view. Today, the tool lists STEP files without a picture |
| Faster opening of large `.3mf` files | The tool will read large `.3mf` files faster, and use several processor cores. Today, the first opening of such a file in the 3D view may take a long time |
| An entry in Unraid's Community Applications | Unraid users will find and install the tool on Unraid's **Apps** page, and will no longer need a command in the terminal |

## Importing and cleaning up

| Feature | Description |
|---|---|
| Imports that start by themselves | The tool will also be able to automatically process finished downloads. Today, an admin manually presses **Prepare**, and then **Run** |
| Repair of incomplete packs | The tool will add the missing files to an incomplete pack from a second, complete download. Today, the second download becomes a separate pack |
| Creator names | An admin will choose whether the tool keeps the creator's name with the pack, so that users can search by creator. An admin will also edit the list of creators in the web interface. Today, the naming rules remove the names of known creators from the names of packs |
| A choice of the packs to rename | The list of proposed pack names will get filters, and a way to leave out single packs. Today, an admin can only type another name for a pack |
| Clean-up steps that run by themselves | An admin will be able to let a clean-up step automatically process the files and folders that the step finds. Today, clean-up steps run automatically only while a library is added |
| Removal of more duplicates | A new option will allow deduplication of files that a library holds more than once. Deduplication will be a separate run, and not a clean-up step, because deduplication changes the library in a way that forces admins and users to rely on the tool's database from then on. Today's clean-up steps remove only a part of the duplicate files |

## Finding and organizing packs

| Feature | Description |
|---|---|
| Subcategories | A category will hold subcategories, such as `Vehicles / Ships` |
| Moving a pack to another library | An admin will move a pack to another library in the web interface. Today, an admin moves the pack's folder in a file manager |
| Search by color | Users will find packs by the colors of their slicer projects, or packs whose colors are all in stock in Spoolman |
| One turn for many models | An admin will turn all the models in a folder upright at once. Today, an admin turns and saves each model on its own in the 3D view |
| Smooth surfaces on large models | The 3D view will show models with more than a million triangles as smoothly as small models. Today, such large models have flat facets |
| Mobile devices | The web interface will first be adapted for mobile devices, so that users can show their models to other people on a phone. Native applications for Android and Apple devices will follow later. Today, the web interface is made for computers |

## The helper

| Feature | Description |
|---|---|
| More files to open from the browser | The helper will open print files, such as `.gcode`, in a program that can show them. The helper will also offer each slicer for every model format which that slicer can read. Today, the helper offers a slicer only for the most common formats |
| A standalone application | A core change of the helper, which will transform it into a standalone application. The goal is for users to be able to perform all the tool's functions directly from their native client, rather than only from the web interface. Today, the helper shows everything but notifications in a menu, which is too small for a workshop with a hundred printers |
| Computers that share an address | The tool will try to recognize the user's computer among several computers with the same address, for example behind a proxy. Today, the user chooses the computer on the **Computers** page |

## Printers, prints and filaments

| Feature | Description |
|---|---|
| Live status of Bambu Lab printers | The tool will show what a Bambu Lab printer is doing, if the tool can read the printer without any risk of changing something on the printer. Today, live status needs a printer that runs Moonraker |
| More print files | The tool will read the slicer settings from Cura's and Simplify3D's print files, and will read PrusaSlicer's binary `.bgcode` files |
| Monitored print folders | New print files will appear on the **Prints** page by themselves. Today, an admin presses **Refresh print archive** |
| Filament statistics | The **Filaments** page will show statistics of the stock, such as the kilograms in stock and on order |
| Preferred filaments | Users will choose a filament for any model. Today, users can save filaments only for slicer projects with several colors |
| Resin | The tool will list bottles of resin, as the tool lists spools of filament today |
| A Spoolman behind a login | The tool will sign in to a Spoolman that asks for a password |

## Installing and running the tool

| Feature | Description |
|---|---|
| Notifications through other services | The tool will send notifications through Discord, Telegram, ntfy or MQTT, for example when a library is ready. The notifications will be optional, because Discord and Telegram need internet access |
| A restore at the first start | A new installation will offer to restore a backup. Today, an admin must first create an account, which the restore then replaces |
| Help in the web interface | The web interface will explain itself in a help section, so that a user does not have to leave the tool to read the manual |
| A smaller Docker image | The image will leave out the parts of its drawing library that the tool never uses |

## Not planned

| Feature | Reason |
|---|---|
| Offsite or cloud backups | The tool works inside a local network. See [Backups](manual/backups.md) |
| A replacement for Spoolman | Spoolman is made for managing filaments. The tool reads the filaments from Spoolman |
| Access from the internet | The security of accounts is basic. See [Accounts](manual/accounts.md) |
| The helper on Macs with an Intel processor | Lack of funding for buying an Intel-based Mac, combined with a probable lack of demand. The helper runs on Macs with Apple's own chip |
