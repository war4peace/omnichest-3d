# Filaments

The **Filaments** page shows the filaments and spools you keep in
[Spoolman](https://github.com/Donkie/Spoolman), a separate program for keeping
track of filament. The tool also uses the filaments to find [colors for a
print](pack-page.md#colors).

> **Spoolman is required.** The tool shows what Spoolman holds. The tool does not
> replace Spoolman, and there are no plans to replace Spoolman.
>
> - Install Spoolman first, and keep your filaments and spools up to date there.
> - If a filament or a spool is missing or wrong in Spoolman, the filament or spool
>   is missing or wrong on the **Filaments** page too.
> - Spoolman has its own developers. Report a problem with Spoolman to them.
> - The tool was tested with Spoolman 0.27.1.
>
> Without Spoolman, the **Filaments** page is empty, and the tool cannot find
> filaments for a print. The rest of the tool works as usual.

![The Filaments page: a color, a brand, a material and the spools of each filament](pictures/filaments.webp)

## Connect Spoolman

*Admins only.*

1. On **Admin / Settings**, under **Spoolman**, type the address at which you open
   Spoolman, such as `http://192.0.2.10:7912`. A ✓ appears when Spoolman answers.
2. Press **Add the missing fields** if you want to record more about your spools,
   such as whether a spool is opened, where you bought it, and whether to dry it
   first.

**Add the missing fields** adds fields to Spoolman. The tool changes nothing else
there: no filament and no spool.

## Find a filament

- Type a brand, a color, a material or a shop. Press **?** for the words that
  search in one place only, such as `material:PETG`.
- The default filtering excludes empty spools. Choose **All** under **State** to
  see them.
- **By color family** groups the filaments by color.
- **Export** saves the list you see as a CSV file.

## Change a filament

You add and change filaments and spools in Spoolman. Press the number of a
filament or a spool to open it there. **Refresh** then reads Spoolman again.

If Spoolman does not answer, the page shows what Spoolman held the last time, and
says when that was.

---

Next page: [Accounts](accounts.md)
