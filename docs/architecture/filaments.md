# Filaments and Spoolman

## Synopsis

A household keeps its filament in [Spoolman](https://github.com/Donkie/Spoolman), and
OmniChest 3D reads the filament there. The tool keeps no list of its own and has no
editor, so the tool and Spoolman can never disagree. A change is made in Spoolman.

| Section | |
|---|---|
| [Reading Spoolman](#reading-spoolman) | What the tool may ask for, and what it does with a bad answer |
| [Spoolman's address](#spoolmans-address) | Where the address comes from, and how it is checked |
| [The heartbeat](#the-heartbeat) | How the tool knows that Spoolman answers |
| [The tool's warnings](#the-tools-warnings) | The orange triangle in the top bar |
| [The Filaments page](#the-filaments-page) | What the page shows, how it is searched, and its export |
| [Where the code is](#where-the-code-is) | The modules |

## Reading Spoolman

One module, `spoolman.py`, talks to Spoolman. The module holds the list of the seven
paths that the tool may read, and refuses any other path before it opens a connection. A
mistake elsewhere in the code therefore cannot change a household's data.

**The tool writes only one thing: its own fields.** An admin can have nine fields added
to Spoolman, such as *Color family* on a filament and *State* on a spool. Spoolman takes
the same request to add a field and to change a field, so the tool first reads the
fields that exist, and adds only the missing fields. The keys of the tool's fields start
with `omnichest_`, so the tool's fields never collide with a household's own fields.

**What answers at the address is not trusted**, because an admin typed the address:

- A redirect is an error, and proxy settings of the machine are ignored. A mistyped
  address cannot send the tool somewhere else.
- A connection is given up after 3 seconds, and a whole request after 30.
- An answer larger than 64 MB is refused. An answer of 64 MB has room for about 100,000
  spools.
- An answer of the wrong shape is read as no answer, or as a missing value, and never
  breaks a page.

**A Spoolman that is off is a normal event, and a wrong answer is an error.** If
something answers at the address, but not as Spoolman does, the message names the
reason: a login is asked for, or the address belongs to another program. The tool cannot
sign in to a Spoolman behind a login.

**The tool asks Spoolman what it can do**, and does not decide by the version number. A
Spoolman without fields of its own is still read, and the page says that this Spoolman
cannot hold the tool's fields.

## Spoolman's address

`OMNICHEST_SPOOLMAN_URL` gives the address, and a value saved on **Admin / Settings**
wins. The tool brings every address to one form: `http://` is added if missing, and what
a browser adds after the address is dropped. A path is kept, because Spoolman can be
served under a path. An address with a user name or a password is refused.

Settings shows a ✓ or a ✕ beside the address. The page asks for the mark after the page
is drawn, so an address that does not answer delays the mark and not the page.

## The heartbeat

A thread asks Spoolman for its health when the server starts, and every 30 seconds after
that. Only the heartbeat knows whether Spoolman answers. Every other part of the tool
asks the heartbeat.

- **Two missed checks in a row count as an outage.** After one missed check, no page
  says anything. After two missed checks, the warning appears and the log gets one line.
  When Spoolman answers again, the warning goes and the log gets another line.
- **The last answer is kept in memory**, with its time and its address. During an outage
  a page shows this copy at once, without waiting for Spoolman. A restart drops the
  copy, and so does a new address.
- **A changed address counts from the next check.** The Settings page tells the
  heartbeat, which never opens the database.

## The tool's warnings

One orange triangle in the top bar holds every warning of the tool, Spoolman's among
them. The list is kept in memory. Each warning has a key, and only the code that raised
a warning takes it away. A warning holds its sentence, the moment it began, and the page
that says more.

| Warning | Found by |
|---|---|
| Spoolman does not answer | The heartbeat |
| The daily backup was not made, here or in the external folder | A check every minute, and the end of each backup |
| The adding of a library has stopped | A check every minute, and the adding itself |
| An archive program is not installed | A check every minute |
| A library that should be monitored is not | The monitoring, after the time set on **Admin / Settings** |

- **An admin can dismiss a warning**, for every account and every helper. The dismissal
  survives a restart, but never hides a new failure. The dismissal ends when the fault
  is fixed, when the fault happens again, and when the tool needs what is missing.
- **The triangle comes and goes without a reload**, because it is drawn with the task
  list, which the page already asks for.
- **The helpers show the same list.** A helper gets the warnings together with the
  running tasks, and hears of a change as soon as the change happens.

## The Filaments page

The page reads everything in one go: the filaments, the spools with the archived ones,
the fields and the currency. The page reads Spoolman when the page opens and on every
search, and does not change by itself. All accounts can open the page. Only an admin
sees the links into Spoolman.

**A row is a filament**, with its spools as lines inside. Spools that would show the
same line share a line, marked *2×*. There are two views of the same rows, a list and
cards by color family, and each account keeps its own choice.

**A column that says nothing is left out.** If every filament has the same diameter, or
no spool has a price, there is no column for the diameter or the price. The rule looks
at everything in Spoolman, not at the search result, so a search never makes a column
come or go. The household's own fields become columns too.

**A weight is shown only when it is known.** An unopened spool without a weight is
*full*. An opened spool from which Spoolman has counted no use is *not known*, because
the household may not record its use.

**The search box works like the search box on the Library page**, with the keys of a
filament. The filters are not a second mechanism: each filter writes its key into the
box, so the box always says what is shown. The search runs in the tool, on what was
read, and each pattern is matched without going back, so no search can hold up the
server. The box starts with `state:!empty`, which hides empty spools.

**Export** writes a CSV file with the spools the page shows, in the same order and under
the same column names. One row is one spool. The values are written as Spoolman holds
them, and the unit stands in the heading.

**When Spoolman does not answer**, the page shows the copy, and says since when. A line
on the page asks the heartbeat every 30 seconds, and says when Spoolman answers again.
The list changes only on **Refresh**. If the page's own read failed while the heartbeat
got its answers, the page keeps the reason of its own failure, because a healthy
heartbeat does not prove that the lists can be read.

## Where the code is

| Module | Holds |
|---|---|
| `spoolman.py` | The connection, the paths and the tool's fields |
| `needed.py` | How code below the web interface says that something was missing |
| `webui/spoolman_watch.py` | The heartbeat and the copy |
| `webui/tool_warnings.py`, `webui/warning_watch.py` | The list of warnings, and what looks for them |
| `webui/routes_filaments.py` | The page, its line about Spoolman and the export |
| `webui/filament_list.py`, `webui/filament_search.py`, `webui/filament_export.py` | The rows, the search and the CSV file |
