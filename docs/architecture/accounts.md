# Accounts and security

## Synopsis

The tool moves and deletes files, so it never answers without a login. The protection is
made for a local network, and prevents mistakes and curious looks. The tool is not made
to face the internet. A VPN is the way to use the tool from outside.

| Section | |
|---|---|
| [Authentication is mandatory](#authentication-is-mandatory) | What is served without a login, and the test that keeps the list short |
| [Two kinds of accounts](#two-kinds-of-accounts) | Admins and viewers, and what happens to a disabled or deleted account |
| [Passwords and sessions](#passwords-and-sessions) | How passwords and sessions are stored, and what a wrong password costs |
| [Forms](#forms) | How a page on another site is kept from sending one |
| [HTTP only](#http-only) | Why there is no built-in encryption |
| [Secrets in backups](#secrets-in-backups) | What a copy of the database never holds |
| [Where the code is](#where-the-code-is) | The modules |

## Authentication is mandatory

Only a few addresses answer without a login: the login page, the first step of the setup
and the restore of a backup while no account exists, the style sheets and scripts, the [helper](helper.md) for the
Mac, and four calls that a helper makes. The first of the four calls gives the server's
name and version. Two calls pair a computer, and grant nothing until a signed-in user
confirms the pairing. The last call checks the helper's key by itself. The Mac's helper
is open because a command in the Mac's terminal fetches it, and a terminal has no login.

**A test holds the list.** The test walks all routes of the server and looks for the
guard of each route. A route without a guard fails the test unless it is on the list. A
test that opened pages could not find a missing guard, because a page without a guard
works perfectly.

After a login, the tool opens the page that was asked for. The tool only opens its own
pages after a login, so a prepared link cannot lead elsewhere.

## Two kinds of accounts

**An admin** can do everything. **A viewer** can browse, search, download, set marks of
their own, and mark models as printed. Finer rights would need an administrator who
understands such rights, and the tool is meant for a household or a workshop.

Only an admin creates accounts. A viewer never sees a hidden pack, and one rule in the
database code decides what is visible, so no page can forget the rule.

- **A disabled account keeps everything it owns.** The account's sessions end and its
  computers lose their keys, in the same transaction.
- **A deleted account leaves what it gave to the library.** The tags of a deleted
  account stay, without an owner, and an admin can take the tags over. The marks,
  sessions and computers of the account go.
- **An admin cannot disable or delete their own account, or the last active admin.**

An admin who forgot the password can set a new password with `omnichest3d user password`
in the server's console. The command gives no new rights, since whoever has the console
can change the database anyway. The command asks for the password and does not accept a
password as an argument, because arguments are visible to others and stay in the shell's
history.

## Passwords and sessions

Passwords are stored as bcrypt hashes. Bcrypt reads only 72 bytes, so the tool refuses a
longer password. Shortening a password silently would make two different passwords
equal.

**A failed login takes three seconds, and nothing is ever locked.** The time is counted
from the start, so an unknown name takes exactly as long as a wrong password. The tool
does not count failed logins for each address: behind a proxy all computers have one
address, and one user's mistakes would lock out everybody. The wait blocks no other
request.

A session is a random token in a cookie, valid for 30 days. **The database holds only
the hash of the token**, and also only the hash of a helper's key, because the database
is copied to places where a valid cookie must not go. A changed password ends all other
sessions of the account. A paired computer stays paired, because the computer has a key
of its own.

## Forms

Every form carries a token that must equal a cookie. A page on another site can make a
browser send a form, but cannot read the cookie. One guard checks both the login and the
token, so no route can check the login and forget the token. A test looks for the check
in every route that changes something.

**A request's body is limited to 1 MB**, before anything reads it. The framework reads a
form before the tool knows who sent it, and without a limit anybody on the network could
fill the server's memory. Only the upload of a database is exempt. The upload's route
first checks that the sender is an admin, and then reads the data itself.

## HTTP only

The tool has no encryption of its own. On a local network, a certificate that no browser
trusts would bring warnings and little safety. Whoever wants encryption puts a reverse
proxy in front. The variable `OMNICHEST_SECURE_COOKIES` then marks the cookies as
*secure*. The variable is off by default, because a browser does not return secure
cookies over plain HTTP, and nobody could sign in.

One function sets all cookies, and a test fails if any other code sets a cookie. A
single cookie without the *secure* mark would undo the protection. The tool does not
trust what a proxy says about the user or the connection.

## Secrets in backups

A backup and an export hold no session, no key of a printer's Moonraker, and only hashes
of passwords and of the helpers' keys. After a restore, everybody signs in again.

## Where the code is

| Module | Holds |
|---|---|
| `webui/auth.py` | Passwords, tokens and cookies |
| `webui/deps.py` | The guards |
| `webui/route_audit.py` | The list of open routes, for the tests |
| `webui/body_limit.py`, `webui/forms.py` | The limit on a body, and large forms |
| `library_db/users.py` | Accounts and sessions |
| `webui/routes_auth.py`, `webui/routes_admin_system.py` | The pages |
