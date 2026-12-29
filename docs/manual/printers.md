# Printers

The **Printers** page shows what each printer is doing, and each printer has a
page with everything it printed.

![The Printers page, with a printer that is printing and one that is ready](pictures/printers.webp)

Live status needs a printer that runs Klipper with Moonraker. You can add any
other printer too, and record prints with it.

**The tool only reads from a printer.** The tool cannot send commands to the
printer.

## Add a printer

*Admins only.*

1. Press **Add printer…**.
2. Type a name. The rack is *1* if you leave it as it is.
3. For live status, type the printer's **Moonraker address**: the address at which
   you open Mainsail or Fluidd, such as `http://192.0.2.20`.
4. An API key is needed only if your printer asks for one.

You can add a printer while it is switched off. The brand, the model, the purpose
and the size are for finding a printer among many.

## Read the page

| Icon | The printer |
|---|---|
| Green circle | is ready |
| Green play sign | is printing |
| Yellow pause sign | is paused |
| Red circle | needs attention |
| Black dot in a gray ring | is off |
| Gray square | has no live status |

Rest the pointer on **(i)** to see more about a printer and its last prints. Press
the card for the printer's page.

If you have many printers, search and filter them, group them by area or purpose,
and choose **Cards** or **List**. Press a state, such as **Printing**, to see
only those printers.

## What a printer printed

The tool reads the print history when a printer comes on and when a print ends.
The tool reads the history while somebody has the **Printers** page open, or while
a computer runs the [helper](slicer.md). What the tool missed is read the next
time.

Each print links to its sliced file on the [Prints](prints.md) page, and from
there to the pack.

*Completed* means that the printer ran the file to its end. The tool cannot know
whether the print came out well.

## Change several printers at once

*Admins only.* Choose **List**, check the printers, and press **Change…**. A box
you leave empty changes nothing.

## Retire a printer

*Admins only.* When you no longer have a printer, press **Retire…** on its page.
Its prints are kept. **Use again…** brings the printer back.

To delete a printer, retire it, then assign its prints to another printer or
delete them. Then press **Delete…**.

---

Next page: [Filaments](filaments.md)
