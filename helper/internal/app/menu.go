// The tray menu's SHAPE, as plain Go.
//
// `internal/app` was Windows-only and therefore untested when this file was
// split out: 1,001 lines that only a Windows computer could run. What the
// menu SAYS is not a Windows question - it is a list of decisions about state
// - so it is decided here, against a plain struct, and app.go supplies the
// state and the click handlers. Since the program logic was split from
// Windows, what the menu offers differently on another desktop comes in
// menuState.Platform.
//
// The same for the line beside the icon: whether the helper is connected,
// needs a library folder, or is pointed at a server whose library has
// moved or that has added one is a decision, and `connectedTo` makes it.
package app

import (
	"fmt"
	"strings"
	"time"

	"omnichest3d/helper/internal/activity"
	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/plaintext"
	"omnichest3d/helper/internal/printers"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

// menuState is everything the menu is a function of. Gathered by the
// caller under its own lock, so nothing here can deadlock and nothing
// here reads a field twice and sees two different values.
type menuState struct {
	// Printers is what the server last said of them, and the states it
	// lists them by.
	Printers protocol.Printers
	// Activity is what the server is doing, as it last said, and the
	// tool's warnings.
	Activity protocol.Activity
	// Clock is now, in this computer's time zone, which a warning's
	// moment is written in.
	Clock time.Time
	// PairingCode is non-empty while a code is waiting to be typed.
	PairingCode string
	Paired      bool
	// Libraries are the server's libraries, each with this computer's
	// folder for it.
	Libraries []libraryLine
	// Downloads is the server's download folder with this computer's
	// folder for it, nil where the server names none: on an account that
	// is no admin's.
	Downloads *libraryLine
	// Prints are the server's print folders, each with this computer's
	// folder for it.
	Prints    []libraryLine
	Headline  string
	StateLine string
	Version   string
	// Update is the version this server ships when it differs from the
	// one running; "" when it does not.
	Update      string
	RunsAtLogin bool
	// BringsToFront is whether what the helper opens comes to the front
	// (config.Config.BringsToFront).
	BringsToFront bool
	// Platform is what this desktop names and offers differently: the
	// start-at-login tick's name, and which of the menu's items it has.
	Platform desktop.Platform
	Slicers  []slicers.Slicer
	// Tested are the slicers ticked as tested on the Computers page; nil until
	// the server has said, when no slicer is called untested.
	Tested map[string]bool
}

// menuActions is what a click means. Every field is filled in by app.go;
// a nil one simply makes its item do nothing, which is what a test
// wants.
type menuActions struct {
	OpenPrinter func(page, name string)
	// OpenTaskPage opens a task's page on the server, a path the server
	// sent (protocol.Client.PageURL decides it is one).
	OpenTaskPage  func(page string)
	OpenComputers func()
	StopPairing   func()
	Pair          func()
	// ChooseLibrary finds or asks for the folder of the server library at
	// `root` - "" for the server's default, before its libraries are known -
	// or of its download folder, by that one's root.
	ChooseLibrary func(root string)
	OpenPacks     func()
	// OpenManual opens the manual, in the browser.
	OpenManual    func()
	ToggleStartup func()
	ToggleFront   func()
	ChangeServer  func()
	OpenLogFolder func()
	// Remove takes the helper off this computer, on a desktop that offers
	// it in the menu (desktop.Platform.RemoveInMenu).
	Remove func()
	// UpdateItself fetches the update and installs it, on a desktop that
	// does (desktop.Platform.UpdatesItself); elsewhere "Update available"
	// opens the Computers page.
	UpdateItself func()
	Quit         func()
	Slicers      slicerActions
}

// slicerActions are the Slicers submenu's clicks.
type slicerActions struct {
	Toggle func(id string, enabled bool)
	Choose func(id, program string)
	Remove func(id string)
	Rescan func()
	Add    func()
}

func buildMenu(state menuState, do menuActions) []desktop.MenuItem {
	var items []desktop.MenuItem
	// Above the printers: the tool's warnings, each opening its page.
	if lines := warningItems(state.Activity, state.Clock, do.OpenTaskPage); len(lines) > 0 {
		items = append(items, lines...)
		items = append(items, desktop.MenuItem{Separator: true})
	}
	if lines := printerItems(state.Printers, state.Platform.PrintersInline, do); len(lines) > 0 {
		items = append(items, lines...)
		items = append(items, desktop.MenuItem{Separator: true})
	}
	// Below the printers, which lead the menu: what the server is doing.
	if lines := taskItems(state.Activity, do.OpenTaskPage); len(lines) > 0 {
		items = append(items, lines...)
		items = append(items, desktop.MenuItem{Separator: true})
	}
	if state.PairingCode != "" {
		items = append(items,
			desktop.MenuItem{Label: "Type this code on the Computers page: " + state.PairingCode, Disabled: true},
			desktop.MenuItem{Label: "Open the Computers page", Do: do.OpenComputers},
			desktop.MenuItem{Label: "Stop pairing", Do: do.StopPairing},
		)
	} else if state.Paired {
		items = append(items, desktop.MenuItem{Label: "Pair again…", Do: do.Pair})
	} else {
		items = append(items, desktop.MenuItem{Label: "Pair with OmniChest 3D…", Do: do.Pair})
	}
	items = append(items, libraryItems(state.Libraries, do.ChooseLibrary)...)
	if state.Downloads != nil {
		items = append(items, folderItem("Download folder", *state.Downloads, do.ChooseLibrary))
	}
	items = append(items, folderItems("Print folder", state.Prints, do.ChooseLibrary)...)
	items = append(items,
		desktop.MenuItem{Label: "Slicers", Children: slicerItems(state.Slicers, state.Tested, do.Slicers, state.Platform.ChoicesInline)},
		desktop.MenuItem{Separator: true},
		desktop.MenuItem{Label: "Open OmniChest 3D", Do: do.OpenPacks},
		desktop.MenuItem{Label: "Open the manual", Do: do.OpenManual},
		desktop.MenuItem{Label: state.Platform.StartAtLogin, Checked: state.RunsAtLogin, Do: do.ToggleStartup},
	)
	if state.Platform.BringToFront {
		// Beside the other tick: unticked, a folder or slicer opened from the
		// WebUI waits on the taskbar instead of coming in front.
		items = append(items, desktop.MenuItem{
			Label: "Bring opened windows to the front", Checked: state.BringsToFront, Do: do.ToggleFront,
		})
	}
	items = append(items,
		desktop.MenuItem{Label: "Change server address…", Do: do.ChangeServer},
		desktop.MenuItem{Label: "Open log folder", Do: do.OpenLogFolder},
	)
	if state.Platform.RemoveInMenu {
		items = append(items, desktop.MenuItem{Label: "Remove from this computer…", Do: do.Remove})
	}
	items = append(items,
		desktop.MenuItem{Separator: true},
		// What the helper is and how it is doing, at the foot of the menu
		// just above Quit, so the printers lead it.
		desktop.MenuItem{Label: state.Headline, Disabled: true},
		desktop.MenuItem{Label: state.StateLine, Disabled: true},
		// Directly above "Update available", so the installed version and the
		// offered one can be read off together. Settings › Apps was the only
		// other place to find it.
		desktop.MenuItem{Label: state.Version, Disabled: true},
	)
	if state.Update != "" {
		update := do.OpenComputers
		if state.Platform.UpdatesItself {
			// A Mac marks what a browser downloads, and an update from My
			// computers would bring macOS's six steps back.
			update = do.UpdateItself
		}
		items = append(items, desktop.MenuItem{
			Label: updateLabel(state.Update),
			Do:    update,
		})
	}
	return append(items,
		desktop.MenuItem{Separator: true},
		desktop.MenuItem{Label: "Quit", Do: do.Quit},
	)
}

// printerItems is one line, Printers, that opens the six states, each
// opening the printers in it. A state with none is greyed. With no
// printer at all there is no line.
//
// A printer's line opens its own web page - Mainsail or Fluidd - rather
// than OmniChest 3D's Printers page; one with no address to open opens
// its page there. One that is off is greyed: its page would not load
// either. The server says which (webui/printer_view.for_menu).
//
// printers.WebPage is what decides the address is openable at all: a
// plain GET to a path such as /printer/emergency_stop stops a printer,
// so a click must never be able to become one.
//
// `inline` puts a state's printers on lines under it, for a desktop that
// cannot show a menu three deep (desktop.Platform.PrintersInline).
func printerItems(answer protocol.Printers, inline bool, do menuActions) []desktop.MenuItem {
	if len(answer.States) == 0 {
		return watchedItems(answer.Printers, do.OpenPrinter)
	}
	if len(answer.Printers) == 0 {
		return nil
	}
	var states []desktop.MenuItem
	for _, state := range answer.States {
		var lines []desktop.MenuItem
		for _, p := range answer.Printers {
			if p.State == state.Key {
				lines = append(lines, printerItem(p, do))
			}
		}
		item := desktop.MenuItem{Label: fmt.Sprintf("%s (%d)", plaintext.Line(state.Name), len(lines))}
		if inline || len(lines) == 0 {
			item.Disabled = true
			states = append(states, item)
			for _, line := range lines {
				line.Label = choiceIndent + line.Label
				states = append(states, line)
			}
			continue
		}
		item.Children = lines
		states = append(states, item)
	}
	return []desktop.MenuItem{{Label: "Printers", Children: states}}
}

// printerItem is a printer's line under its state.
func printerItem(p protocol.Printer, do menuActions) desktop.MenuItem {
	item := desktop.MenuItem{Label: printers.Line(p)}
	name, page := p.Name, p.Page
	switch web := printers.WebPage(p); {
	case web != "" && do.OpenPrinter != nil:
		item.Do = func() { do.OpenPrinter(web, name) }
	case web == "" && page != "" && do.OpenTaskPage != nil:
		item.Do = func() { do.OpenTaskPage(page) }
	default:
		item.Disabled = true
	}
	return item
}

// watchedItems is a line per printer with live status, from a server from
// before the states.
func watchedItems(watched []protocol.Printer, open func(page, name string)) []desktop.MenuItem {
	var items []desktop.MenuItem
	for _, p := range watched {
		item := desktop.MenuItem{Label: printers.Line(p), Disabled: !p.Online}
		if page := printers.WebPage(p); page != "" && p.Online && open != nil {
			name := p.Name
			item.Do = func() { open(page, name) }
		}
		items = append(items, item)
	}
	return items
}

// taskItems are what the server is doing: a line a running task with its
// details in a submenu and "Open its page"; a greyed line a paused task;
// and a line a job whose last run failed, with what went wrong, for as
// long as the server lists it - the time its top bar's dot is red - so a
// notification Windows held back for its quiet hours still leaves a
// trace. A viewer's key sends no details, no page and nothing paused or
// failed: its tasks are greyed lines.
//
// Nothing here pauses or stops a task: its page has the buttons. The
// menu shows what was true when it opened; the tooltip follows every
// answer.
func taskItems(now protocol.Activity, open func(page string)) []desktop.MenuItem {
	var items []desktop.MenuItem
	for _, task := range now.Tasks {
		items = append(items, withDetails(activity.Line(task), activity.Details(task), task.Page, open))
	}
	for _, paused := range now.Paused {
		items = append(items, desktop.MenuItem{Label: plaintext.Line(paused.Words), Disabled: true})
	}
	for _, failed := range activity.Failed(now) {
		items = append(items, withDetails(activity.FailedLine(failed), activity.Lines(failed), failed.Page, open))
	}
	return items
}

// warningItems are a line a warning, as the top bar's orange icon lists
// them: one that opens its page when clicked, by the path rule a task's
// "Open its page" keeps, or a greyed line when the account cannot open
// the page (a plain user's, for an admin's page).
func warningItems(a protocol.Activity, clock time.Time, open func(page string)) []desktop.MenuItem {
	var items []desktop.MenuItem
	for _, w := range a.Warnings {
		line := activity.WarningLine(w, clock)
		if line == "" {
			continue
		}
		if w.Page == "" {
			items = append(items, desktop.MenuItem{Label: line, Disabled: true})
			continue
		}
		item := desktop.MenuItem{Label: line}
		if open != nil {
			page := w.Page
			item.Do = func() { open(page) }
		}
		items = append(items, item)
	}
	return items
}

// withDetails is a line whose submenu holds its details, greyed, and
// "Open its page" - or, with neither, a greyed line on its own.
func withDetails(label string, details []string, page string, open func(page string)) desktop.MenuItem {
	var children []desktop.MenuItem
	for _, detail := range details {
		children = append(children, desktop.MenuItem{Label: detail, Disabled: true})
	}
	if page != "" {
		if len(children) > 0 {
			children = append(children, desktop.MenuItem{Separator: true})
		}
		item := desktop.MenuItem{Label: "Open its page"}
		if open != nil {
			item.Do = func() { open(page) }
		}
		children = append(children, item)
	}
	if len(children) == 0 {
		return desktop.MenuItem{Label: label, Disabled: true}
	}
	return desktop.MenuItem{Label: label, Children: children}
}

// trayLook is the icon and its tooltip, from how the helper is connected
// and what the server is doing: while a task runs, the icon carries its
// green mark and the tooltip a line a task; while a print is under way,
// a blue mark in the other corner and a line a print, before the tasks,
// its finish in this computer's clock at `clock`; while the tool has a
// warning, a yellow mark at the top right and a line a warning, first of
// all. `update`, the newer helper the server offers or "", brings the
// yellow mark too, and a line after the warnings', until this helper is
// that build: the notification that tells it goes, the mark stays. The
// attention icon outranks the marks - it asks the user to do something,
// the marks only say what is going on.
func trayLook(
	icon desktop.Icon, line string, now protocol.Activity, prints []protocol.Printer, clock time.Time, update string,
) (desktop.Icon, string) {
	if icon == desktop.IconNormal {
		switch busy, printing := activity.Busy(now), printers.Printing(prints); {
		case busy && printing:
			icon = desktop.IconBusyPrinting
		case busy:
			icon = desktop.IconBusy
		case printing:
			icon = desktop.IconPrinting
		}
		if activity.Warned(now) || update != "" {
			icon = desktop.Warned(icon)
		}
	}
	first := activity.WarningLines(now, clock)
	if update != "" {
		first = append(first, updateLabel(update))
	}
	first = append(first, printers.Glances(prints, clock)...)
	return icon, activity.Tooltip(line, first, now)
}

// updateLabel is the menu's line for a newer helper, and its line in the
// tooltip.
func updateLabel(version string) string {
	return "Update available (" + version + ")"
}

// libraryLine is one of the server's libraries, as the menu shows it.
type libraryLine struct {
	Root  string
	Label string
	// Path is the folder as the user chose it, or "" for none.
	Path string
}

// libraryItems is a "Library folder" line per server library, each
// opening the chooser for that library. One library reads as it always
// has; with several, each line names its library. Before the server's
// libraries are known, one line chooses the folder for its default.
func libraryItems(lines []libraryLine, choose func(root string)) []desktop.MenuItem {
	if len(lines) == 0 {
		lines = []libraryLine{{}}
	}
	return folderItems("Library folder", lines, choose)
}

// folderItems is a line for each of the server's folders of one kind,
// named for its own where there are several.
func folderItems(kind string, lines []libraryLine, choose func(root string)) []desktop.MenuItem {
	items := make([]desktop.MenuItem, 0, len(lines))
	for _, line := range lines {
		name := kind
		if len(lines) > 1 {
			name += " for " + plaintext.Line(line.Label)
		}
		items = append(items, folderItem(name, line, choose))
	}
	return items
}

// folderItem is the menu's line for one of the server's folders: this
// computer's folder for it, and the chooser when it is clicked.
func folderItem(name string, line libraryLine, choose func(root string)) desktop.MenuItem {
	item := desktop.MenuItem{Label: libraryLabel(name, line.Path)}
	if choose != nil {
		item.Do = func() { choose(line.Root) }
	}
	return item
}

// downloadsLine is the server's download folder, as the menu shows it.
func downloadsLine(server *protocol.Downloads, cfg config.Config) *libraryLine {
	if server == nil || server.Root == "" {
		return nil
	}
	line := libraryLine{Root: server.Root}
	if l, ok := cfg.DownloadsFor(server.Root); ok {
		line.Path = l.Path
	}
	return &line
}

// printsLines are the server's print folders, as the menu shows them.
func printsLines(server []protocol.ServerLibrary, cfg config.Config) []libraryLine {
	var lines []libraryLine
	for _, s := range server {
		line := libraryLine{Root: s.Root, Label: s.Label}
		if l, ok := cfg.PrintsFor(s.Root); ok {
			line.Path = l.Path
		}
		lines = append(lines, line)
	}
	return lines
}

// libraryLines are the server's libraries, each with this computer's
// folder for it - or, before the server has listed them, the libraries
// this computer has folders for.
func libraryLines(server []protocol.ServerLibrary, cfg config.Config) []libraryLine {
	if len(server) == 0 {
		for _, l := range cfg.Mapped() {
			server = append(server, protocol.ServerLibrary{Root: l.ServerRoot, Label: l.Label})
		}
	}
	lines := make([]libraryLine, 0, len(server))
	for _, s := range server {
		line := libraryLine{Root: s.Root, Label: s.Label}
		if line.Label == "" {
			line.Label = protocol.LastFolder(s.Root)
		}
		if l, ok := cfg.LibraryFor(s.Root); ok {
			line.Path = l.Path
		}
		lines = append(lines, line)
	}
	return lines
}

func libraryLabel(name, path string) string {
	if path == "" {
		return name + ": not set…"
	}
	return name + ": " + path + "…"
}

// slicerItems are the Slicers submenu. A slicer not ticked as tested on
// the Computers page says so, once the server has said which are (`tested` not
// nil); one added by hand never does - whoever added it vouched for it.
// `inline` puts a slicer's choices on lines under it (inlineChoices).
func slicerItems(list []slicers.Slicer, tested map[string]bool, do slicerActions, inline bool) []desktop.MenuItem {
	items := make([]desktop.MenuItem, 0, len(list)+4)
	if len(list) == 0 {
		items = append(items, desktop.MenuItem{Label: "None found", Disabled: true})
	}
	for _, slicer := range list {
		slicer := slicer
		label := slicer.Label()
		if tested != nil && !tested[slicer.ID] && !slicer.Custom {
			label += " (not yet tested)"
		}
		item := desktop.MenuItem{Label: label, Checked: slicer.Enabled}
		if do.Toggle != nil {
			item.Do = func() { do.Toggle(slicer.ID, !slicer.Enabled) }
		}
		var children []desktop.MenuItem
		if len(slicer.Alternatives) > 1 {
			for _, install := range slicer.Alternatives {
				install := install
				child := desktop.MenuItem{
					Label:   "Use " + install.InstallLabel(),
					Checked: winpath.Equal(install.Program, slicer.Program),
				}
				if do.Choose != nil {
					child.Do = func() { do.Choose(slicer.ID, install.Program) }
				}
				children = append(children, child)
			}
		}
		if slicer.Custom {
			remove := desktop.MenuItem{Label: "Remove"}
			if do.Remove != nil {
				remove.Do = func() { do.Remove(slicer.ID) }
			}
			children = append(children, remove)
		}
		if inline {
			items = append(items, item)
			items = append(items, inlineChoices(children)...)
			continue
		}
		if len(children) > 0 {
			// The item itself moves inside its own submenu, so a slicer
			// with alternatives can still be switched on and off.
			item.Children = append(
				[]desktop.MenuItem{{Label: label, Checked: slicer.Enabled, Do: item.Do}, {Separator: true}},
				children...,
			)
			item.Do = nil
		}
		items = append(items, item)
	}
	return append(items,
		desktop.MenuItem{Separator: true},
		desktop.MenuItem{Label: "Rescan", Do: do.Rescan},
		desktop.MenuItem{Label: "Add a slicer…", Do: do.Add},
	)
}

// choiceIndent sets a slicer's choices in under its own line.
const choiceIndent = "      "

// inlineChoices are a slicer's choices as lines under it in the Slicers
// menu, for a desktop that draws a menu three deep badly
// (desktop.Platform.ChoicesInline): another install to use, the one in
// use being the slicer's own line already, and Remove.
func inlineChoices(children []desktop.MenuItem) []desktop.MenuItem {
	var out []desktop.MenuItem
	for _, child := range children {
		if child.Checked {
			continue
		}
		child.Label = choiceIndent + child.Label
		out = append(out, child)
	}
	return out
}

// connected is what one answered wait means for the icon and the line
// beside it.
type connected struct {
	Icon desktop.Icon
	Line string
	// Added are the server's libraries this helper has no folder for and
	// has not told the user about: a library the server added, or the
	// new root of one that moved. Said once, in Notice, and then counted
	// as seen - rather than every ten seconds.
	Added  []protocol.ServerLibrary
	Notice string
}

// connectedTo decides it, from the account, the libraries this helper has
// a folder for, the server's libraries as the wait found them, and the
// roots the user has already been told about.
//
//   - No folder at all: the attention icon, until one is chosen.
//   - A library the server moved - one listed under the name of a library
//     this computer has a folder for, at a root that is no longer listed
//     (a repoint keeps the name): the attention icon for as long as that
//     is so, and a balloon once.
//   - A library the server added: the attention icon and a balloon, once.
//   - A library with no folder that the user has been told about: the
//     line says which. A computer need not have a folder for every
//     library, so the icon is normal - unless no library the server lists
//     has a folder here, when nothing can be opened at all.
//
// A library this computer has a folder for that has left the list - set
// aside, or forgotten - is not news: the line names the libraries still
// listed that have no folder. It used to say "The server's library
// changed" whenever no listed library had a folder, the one-library rule
// for a move, which read setting stl_lib aside, with Models listed and
// already seen, as a move.
func connectedTo(account string, mapped []config.Library, server []protocol.ServerLibrary, seen []string) connected {
	line := "Connected"
	if account != "" {
		line = "Connected as " + account
	}
	if len(mapped) == 0 {
		return connected{Icon: desktop.IconAttention, Line: line + ", no library folder set"}
	}
	var mappedRoots, listed []string
	for _, l := range mapped {
		mappedRoots = append(mappedRoots, l.ServerRoot)
	}
	for _, library := range server {
		listed = append(listed, library.Root)
	}
	var missing, moved, movedNews, added []protocol.ServerLibrary
	for _, library := range server {
		if contains(mappedRoots, library.Root) {
			continue
		}
		missing = append(missing, library)
		news := !contains(seen, library.Root)
		switch {
		case movedHere(library, mapped, listed):
			moved = append(moved, library)
			if news {
				movedNews = append(movedNews, library)
			}
		case news:
			added = append(added, library)
		}
	}
	what := connected{Added: append(append([]protocol.ServerLibrary{}, movedNews...), added...)}
	var notices []string
	if len(movedNews) > 0 {
		notices = append(notices, "The server moved "+libraryNames(movedNews, "the library ")+". Choose "+
			pick(movedNews, "its folder", "their folders")+" again from the helper's menu.")
	}
	if len(added) > 0 {
		notices = append(notices, "The server has "+libraryNames(added, "a library ")+
			" this computer has no folder for. Choose "+pick(added, "its folder", "their folders")+" from the helper's menu.")
	}
	what.Notice = strings.Join(notices, " ")
	switch {
	case len(moved) > 0:
		what.Icon, what.Line = desktop.IconAttention, "The server moved "+libraryNames(moved, "the library ")
	case len(added) > 0:
		what.Icon, what.Line = desktop.IconAttention, "The server added "+libraryNames(added, "the library ")
	case len(missing) > 0 && len(missing) == len(server):
		what.Icon, what.Line = desktop.IconAttention, line+", no folder for "+libraryNames(missing, "")
	case len(missing) > 0:
		what.Icon, what.Line = desktop.IconNormal, line+", no folder for "+libraryNames(missing, "")
	default:
		what.Icon, what.Line = desktop.IconNormal, line
	}
	return what
}

// movedHere is whether `library`, which this computer has no folder for,
// is one it does have a folder for at an earlier root: the same name, and
// that root no longer listed.
func movedHere(library protocol.ServerLibrary, mapped []config.Library, listed []string) bool {
	if library.Label == "" {
		return false
	}
	for _, l := range mapped {
		if l.Label == library.Label && !contains(listed, l.ServerRoot) {
			return true
		}
	}
	return false
}

// pick is `one` for a single library and `several` for more.
func pick(libraries []protocol.ServerLibrary, one, several string) string {
	if len(libraries) == 1 {
		return one
	}
	return several
}

// libraryNames is "Models" (after `one`), or "2 libraries".
func libraryNames(libraries []protocol.ServerLibrary, one string) string {
	if len(libraries) == 1 {
		return one + libraries[0].Label
	}
	labels := make([]string, len(libraries))
	for i, l := range libraries {
		labels[i] = l.Label
	}
	return fmt.Sprintf("%d libraries (%s)", len(libraries), strings.Join(labels, ", "))
}

func contains(list []string, want string) bool {
	for _, item := range list {
		if item == want {
			return true
		}
	}
	return false
}
