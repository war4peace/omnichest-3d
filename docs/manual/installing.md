# Installing

OmniChest 3D runs in Docker, on Unraid or on any other Linux computer with a
64-bit Intel or AMD processor. You open it in a web browser, from any computer
on your network.

## Choose the folders

The tool sees only the folders you give it. Choose them first:

| Folder | Holds | Choose |
|---|---|---|
| **Library** | Your models: folders of categories, each holding packs | The folder you keep your models in, or an empty one. You can have several libraries. |
| **Downloads** | New downloads, until you import them | A folder of its own. An import deletes each download once its models are in a library. |
| **Unpacking** | Archives while they are unpacked | A fast disk with room for your largest download. The tool unpacks only while 54 GB stay free there. |
| **App data** | The database, the thumbnails, the settings and the log | A disk in the same computer, an SSD if you have one. |
| **Backups** | The daily backups of the database | Optional. Without this folder, the backups go into the app data. |
| **External backups** | A second backup, kept somewhere else | Optional. A folder on another disk or another machine. |
| **Prints** | Sliced files that are not in a library | Optional. |

> **Never put the app data on a network share.** A database on a share can be
> damaged beyond repair. The other folders may be shares.

## On Unraid

1. Open Unraid's terminal and fetch the template:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-omnichest-3d.xml \
     https://raw.githubusercontent.com/war4peace/unraid-templates/main/templates/omnichest-3d.xml
   ```

2. On the **Docker** page, press **Add Container**. Under **Template**, choose
   *omnichest-3d*.
3. Fill in the folders. **Library** and **Download folder** are empty, and
   **Unpacking** and **App data** start in `appdata`. If `appdata` is on a small
   disk, choose another folder for **Unpacking**.
4. Press **Apply**. When the container has started, click its icon and choose
   **WebUI**.

For a second library, press **Add another Path, Port, Variable, Label or
Device** in the template. The container path is `/libraries/` and a name, such
as `/libraries/miniatures`.

## On another Linux computer

1. Install Docker with its Compose plugin.
2. Make a folder for the tool, and in it a file called `compose.yaml`:

   ```yaml
   services:
     omnichest-3d:
       image: war4peace/omnichest-3d:latest
       container_name: omnichest-3d
       restart: unless-stopped
       stop_grace_period: 60s
       ports:
         - "9791:9791"
       environment:
         PUID: 1000
         PGID: 1000
       volumes:
         - ./appdata:/config
         - ./scratch:/scratch
         - /path/to/downloads:/downloads
         - /path/to/models:/libraries/models
         # A second library, the backups and the prints are optional:
         # - /path/to/miniatures:/libraries/miniatures
         # - /path/to/backups:/backups
         # - /path/to/another-disk:/external-backups
         # - /path/to/prints:/prints/sliced
   ```

3. Put your own folders before each colon. What follows the colon stays as it
   is, apart from the names after `/libraries/` and `/prints/`.
4. Set `PUID` and `PGID` to the user who owns your models. The command `id`
   shows both numbers.
5. In the same folder, start the tool with `docker compose up -d`.

## Open the tool

Open `http://<your server>:9791` in a browser. The first visit starts a short
wizard: see [The first setup](first-setup.md).

A page that says a folder cannot be written means that the user in `PUID` and
`PGID` may not write there. The tool takes over its own folders by itself, but
never changes who owns a library, the downloads, the prints or the external
backups.

## Change a folder later

Change the folder in the Unraid template or in `compose.yaml`, then apply the
template or run `docker compose up -d`. The tool restarts with the new folder.
To move the app data, stop the container and move the whole folder first.

A library added this way is not in use until you add it on **Admin /
Libraries**: see [Libraries](libraries.md).

## Stop the tool

You can stop the container at any time, even while the tool is performing an activity. Adding a
library and drawing thumbnails continue at the next start. An import stops where
it is: finished packs stay in the library, and the other downloads wait for the
next import.

## Update

**Back up the database first.** Press **Back up now** on **Admin / Database**. A
new version may change the database, and only that backup brings you back to the
version you had.

- **On Unraid**, press **Check for Updates** on the **Docker** page, then
  **apply update** beside the container.
- **Elsewhere**, run `docker compose pull`, then `docker compose up -d`.

Every page shows the version of the tool beside the title **OmniChest 3D**.

Everything you set and marked is in the app data, and stays. The first start
after an update can take a few minutes with a large library. You can follow the progress in the container's log.

## Internet access

The tool is made to work inside your local network. Only installing and updating the
tool need internet access, to download the image. After that, the core functionality
needs no internet access, and the tool sends no data outside your network:

- The tool connects only to Spoolman and to your printers, at the addresses you
  type.
- The web pages load nothing from the internet.
- The helper connects only to the tool.

Future features, such as notifications through other services, may use the
internet. Such features will be optional.

## Reach the tool from outside your network

The tool is made for a private network, at home or in a small business, so do not
open its port to the internet. To use the tool from outside, connect to that
network with a VPN, such as WireGuard or Tailscale. Unraid has WireGuard built in.

## Remove the tool

Remove the container and delete its app data. Your libraries stay as they are:
ordinary folders, which every program can open.

---

Next page: [The first setup](first-setup.md)
