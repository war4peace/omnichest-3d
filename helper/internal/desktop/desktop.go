// Package desktop is what the helper's program logic needs from the
// computer it runs on, and nothing else. internal/app is written against
// it and builds everywhere; internal/winapi implements it on Windows.
// Nothing here calls a platform: it is types and interfaces, so
// internal/app can be driven in tests by a fake desktop on the Linux
// server that builds it.
package desktop

import (
	"context"

	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/slicers"
)

// The tray's own vocabulary: a menu is a list of these, and the icon is
// one of a few. Here rather than in internal/winapi, which names them
// for its own code, so that the menu can be decided in plain Go.

// MenuItem is one line of the tray menu. A Separator has nothing else
// set; an item with Children is a submenu.
type MenuItem struct {
	Label     string
	Checked   bool
	Disabled  bool
	Separator bool
	Children  []MenuItem
	// Do runs when the item is clicked, on a goroutine of its own, so a
	// dialog never blocks the tray.
	Do func()
}

// Icon says which of the program's icons to show.
type Icon int

const (
	// IconNormal is the everyday icon; IconAttention says something
	// needs the user (not paired, or the server cannot be reached).
	IconNormal Icon = iota
	IconAttention
	// IconBusy is the everyday icon with a mark: the server is running a
	// task.
	IconBusy
	// IconPrinting is the everyday icon with a blue mark in the other
	// corner: a printer has a print under way; IconBusyPrinting carries
	// both marks.
	IconPrinting
	IconBusyPrinting
	// IconWarning is the everyday icon with a yellow mark at the top
	// right: the tool has a warning. The other three carry it beside the
	// busy and printing marks; the attention icon has no twin, as it
	// outranks every mark.
	IconWarning
	IconBusyWarning
	IconPrintingWarning
	IconBusyPrintingWarning
)

// Warned is the icon with the warning's mark, or `icon` itself when it
// has no twin that carries one: the attention icon, or one already
// warned.
func Warned(icon Icon) Icon {
	switch icon {
	case IconNormal:
		return IconWarning
	case IconBusy:
		return IconBusyWarning
	case IconPrinting:
		return IconPrintingWarning
	case IconBusyPrinting:
		return IconBusyPrintingWarning
	}
	return icon
}

// Tray is the icon by the clock, its tooltip, its notifications and the
// menu it opens. Every method but Run is safe from any goroutine.
type Tray interface {
	// Run shows the icon and returns once Quit is called. It is called
	// on the goroutine main locked to its thread. `menu` is asked for
	// the menu each time one is opened; `clicked` runs when a
	// notification shown by Notify is clicked.
	Run(title string, menu func() []MenuItem, clicked func()) error
	// SetState changes the icon and its tooltip.
	SetState(icon Icon, tooltip string)
	// Notify shows a notification.
	Notify(title, text string)
	// NotifyThen shows one that runs `click` when it is clicked, instead
	// of Run's `clicked`.
	NotifyThen(title, text string, click func())
	// Quit ends Run, and is safe twice.
	Quit()
	// Quitting is closed once Quit has been called.
	Quitting() <-chan struct{}
}

// Answer is the button a three-way question was answered with.
type Answer int

const (
	Cancelled Answer = iota
	Yes
	No
)

// Dialogs are the windows that tell the person something or ask them.
// Each waits for its answer, and only one is open at a time
// (internal/app's dialog queue sees to that). All of them carry the
// helper's name in their title bar.
type Dialogs interface {
	// Info, Warning and Error tell, and wait for OK.
	Info(text string)
	Warning(text string)
	Error(text string)
	// InfoUntil is Info that also closes by itself once ctx is done:
	// the pairing code's window, gone the moment the key arrives.
	InfoUntil(ctx context.Context, text string)
	// Question asks OK or Cancel, and is true for OK.
	Question(text string) bool
	// YesNoCancel asks with three buttons, named Yes, No and Cancel.
	YesNoCancel(text string) Answer
	// Ask asks with buttons named for what they do - `ok`, then `extra`
	// when it is not "", then `cancel` - where the desktop draws a button
	// around any name (Platform.OpensShares' Linux); Windows' message box
	// keeps OK, No and Cancel, which the text explains. Yes for `ok`, No
	// for `extra`, Cancelled for `cancel` or a closed window.
	Ask(text, ok, extra, cancel string) Answer
	// Entry asks for one line, starting from `text`; false when
	// cancelled. Its prompt is one short line (guard's
	// TestFixedSizeDialogsGetOneShortLine).
	Entry(prompt, text string) (string, bool)
	// List picks one of `items`, `chosen` picked to begin with.
	List(prompt string, items []string, chosen string) (string, bool)
	// ListMultiple ticks any of `items`, `chosen` ticked to begin with.
	ListMultiple(prompt string, items []string, chosen []string) ([]string, bool)
	// ChooseFolder picks a folder, starting at `start`.
	ChooseFolder(title, start string) (string, bool)
	// ChooseProgram picks a program, for Add a slicer.
	ChooseProgram(title string) (string, bool)
}

// Platform is what a person reads, and what the menu offers, that
// differs from one desktop to another. Everything else the helper says
// is the same everywhere, and lives in internal/app.
type Platform struct {
	// Name is what the helper tells the server it runs on, with every
	// wait: "windows".
	Name string
	// UnnamedComputer is the name a computer is paired under when it
	// has no host name: "Windows PC".
	UnnamedComputer string
	// TrayPlace says where the tray icon is: "by the clock".
	TrayPlace string
	// FolderExample is the example in the library folder question,
	// written as that platform writes a path.
	FolderExample string
	// NotFound is said when no folder for a library was found, before
	// the folder is asked for: what to do so it is found next time.
	// Windows says nothing there.
	NotFound string
	// FileManager names what shows a folder, in "Opening <pack> in
	// Explorer.": "Explorer".
	FileManager string
	// NotAProgram ends "<file> ..., so it was not added." when Add a
	// slicer is given something that is not a program.
	NotAProgram string
	// StartAtLogin is the menu's tick for starting at login.
	StartAtLogin string
	// BringToFront is whether the menu offers "Bring opened windows to the
	// front": on Windows a new window can be held back on the taskbar, and
	// the person decides.
	BringToFront bool
	// RemoveInMenu is whether the menu offers "Remove from this
	// computer…", for a desktop that has no list of installed programs
	// to remove the helper from.
	RemoveInMenu bool
	// OpensShares is whether the helper can ask this desktop to open the
	// share a library is on (Desktop.OpenShare), and offers *Open the share*:
	// Linux's Files and Dolphin can, with their own sign-in, and a Mac
	// through NetFS. Windows tries the share's address itself instead.
	OpensShares bool
	// ChoicesInline is whether a slicer's choices - another install to
	// use, Remove for one added by hand - are lines under it in the
	// Slicers menu rather than a menu of their own: GNOME draws a menu
	// three deep as a strip one line tall that scrolls.
	ChoicesInline bool
	// PrintersInline is whether the printers in a state are lines under it
	// in the Printers menu rather than a menu of their own, for the same
	// reason: GNOME alone, since Plasma opens three menus beside one
	// another.
	PrintersInline bool
	// UpdatesItself is whether the menu's "Update available" fetches the
	// update from the server and installs it (Desktop.StartUpdate) rather
	// than opening the Computers page: a Mac marks a download from a browser,
	// and macOS's six steps would come back at every update. Windows and
	// Linux open the Computers page.
	UpdatesItself bool
	// CannotReach ends "That server could not be reached:" when the
	// address the person typed did not answer: what on this desktop can
	// stop a helper reaching a server that is there. A Mac asks once
	// whether the helper may find devices on the local network, and
	// refuses every connection until it is answered. Windows and Linux say
	// nothing there.
	CannotReach string
	// Refused is what to say of a paired helper whose every connection
	// this desktop refuses: a Mac can go on refusing one it has allowed,
	// after an update. Windows and Linux never do, and leave it empty.
	Refused Refusal
}

// Refusal is what a person is told while the desktop itself seems to
// keep the helper from the network: Line in the menu and the icon's
// tooltip, Notice once, as a notification.
type Refusal struct {
	Line, Notice string
}

// Desktop is one computer, as the program logic sees it: its tray and
// dialogs, the shell that opens pages, folders and programs, starting at
// login, a newer copy's request to quit, and how slicers and the
// library's folder are found there.
type Desktop interface {
	opener.Files
	opener.Launcher

	// Tray is the icon. Asked once, before Run.
	Tray() Tray
	// Dialogs are the windows that ask.
	Dialogs() Dialogs
	// Platform is what differs in the words and the menu.
	Platform() Platform
	// Paths are the rules the paths a request names are checked and
	// joined by.
	Paths() opener.Paths

	// OpenURL opens a web page in the person's browser: http and https
	// only, and nothing else is ever handed to the shell.
	OpenURL(address string) error

	// RunsAtLogin is whether the helper starts when the person logs in,
	// and SetRunAtLogin turns that on, for `program`, or off.
	RunsAtLogin() bool
	SetRunAtLogin(program string, on bool) error
	// SetBringToFront is the menu's "Bring opened windows to the front"
	// (Platform.BringToFront); a desktop without it ignores it.
	SetBringToFront(on bool)
	// ListenForQuit calls `quit` when a newer copy of the helper asks
	// this one to stop, which is how an update replaces it. The function
	// it returns stops listening.
	ListenForQuit(quit func()) (stop func(), err error)

	// FindSlicers looks for the slicers installed here, and gives what
	// it passed over, with the reason, for the log.
	FindSlicers() ([]slicers.Found, []slicers.Skipped)
	// ProgramName is the name Add a slicer offers for a program the
	// person picked: what the program calls itself, or its file's name.
	ProgramName(program string) string

	// SearchLibrary looks for the folder this computer sees the server's
	// library `serverRoot` at, keeping one only where the server's sample
	// folders are; nil when none is found. `share` is the share the server
	// says it is on, smb://server/share or "": Windows tries it after its
	// mapped drives; Linux looks only in the shares already open.
	SearchLibrary(ctx context.Context, serverRoot, share string, samples [][]string) *library.Match
	// MappedHosts are the servers this computer has a network drive mapped
	// to, which it reaches with the person's own sign-in already: a share
	// the server names on one of them is tried with no question. Windows
	// only; nil elsewhere.
	MappedHosts() []string
	// CheckLibrary tries the folder the person picked against the same
	// samples.
	CheckLibrary(ctx context.Context, folder string, samples [][]string) library.Match

	// ShareOf is the share `folder` is on, smb://server/share, and the
	// folder the share begins at in it, when this desktop opened that
	// share and can open it again - gvfs's and kio-fuse's folders name
	// the server and the share - whether or not it is open now. "" for
	// any other folder, and on Windows.
	ShareOf(folder string) (address, root string)
	// StartUpdate starts the helper in `archive`, an update fetched from
	// the server and checked against what it offered, which then
	// replaces this copy as a downloaded one does: it asks this one to
	// quit (ListenForQuit), installs itself and starts the installed
	// copy. Only where Platform.UpdatesItself.
	StartUpdate(archive string) error

	// OpenShare asks the desktop to open the share at `address`,
	// smb://server/share, the desktop asking for a password if it needs
	// one, and returns the folder the share opened at, once it has; an
	// error when ctx ends first or the desktop cannot. Only where
	// Platform.OpensShares.
	OpenShare(ctx context.Context, address string) (string, error)
}
