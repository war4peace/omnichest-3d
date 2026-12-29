# Accounts

Everyone who uses the tool signs in with an account. An account is an **admin** or
a **viewer**.

> **Account security is basic.** The tool is made for personal use, a family or a
> small business.
>
> - Do NOT open the tool to the internet, to the public or to the customers of a
>   shop. To use the tool from outside your network, use a VPN: see
>   [Installing](installing.md#reach-the-tool-from-outside-your-network).
> - The tool has no two-factor sign-in, does not lock an account after wrong
>   passwords, and does not encrypt the connection between the browser and the
>   server.
> - Viewer accounts are meant for people you trust, such as your partner or your
>   children. A viewer account has basic limits, which prevent data from being
>   removed by accident, and nothing beyond that.
> - A viewer account does not protect the files on a share. Anyone who has write
>   access to the share can change or delete the files there, outside the tool.
> - The developer is not responsible for security breaches, or for the security
>   limitations of the tool. The tool comes without any warranty: see the
>   [license](../../LICENSE).

| | Viewer | Admin |
|---|---|---|
| Browse, search and download | Yes | Yes |
| Favorites and the wishlist | Yes | Yes |
| Add and hide tags | Yes | Yes |
| Record a print, save color templates | Yes | Yes |
| Open models with the helper | Yes | Yes |
| Remove a tag from a pack, for everyone | No | Yes |
| See hidden packs | No | Yes |
| Import, rename, move, merge and delete packs | No | Yes |
| Manage libraries, printers, accounts, backups and settings | No | Yes |

## Add an account

*Admins only.* On **Admin / Users**, under **Add user**, type a name and a password
of at least 8 characters, choose the role, and press **Add user**.

## Change your password

Open **Account** in the menu (☰). Every other browser that is signed in with your
account is signed out. Your paired computers stay paired.

If you have forgotten your password, ask an admin to set a new one on **Admin /
Users**.

### The only admin forgot the password

Set a new password from the container's console:

1. Open the console. On Unraid, click the container's icon and choose **Console**.
   Elsewhere, type `docker exec -it omnichest-3d sh`.
2. Type the command with the name of the account, here *Anna*:

   ```bash
   omnichest3d user password Anna
   ```

3. Type the new password, and then the same password again. The console shows
   nothing while you type.

Every browser that is signed in with the account is signed out. If you have
forgotten the name too, `omnichest3d user list` lists every account.

## Stop somebody from signing in

*Admins only.*

- **Disable** keeps everything the account has, and can be taken back. After you
  enable the account again, its computers must be paired again.
- **Delete…** deletes the account with its favorites, its wishlist entries and its
  paired computers. The tags the user added to packs stay. **A deleted account
  cannot be restored.**

You cannot disable or delete your own account.

---

Next page: [Backups](backups.md)
