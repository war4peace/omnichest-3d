//go:build darwin

package macdesk

import (
	"context"

	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/dialogs"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/opener"
)

// Icons are the tray's pictures, PNGs, one for each desktop.Icon.
type Icons map[desktop.Icon][]byte

// Desktop is a Mac as the program logic sees it (desktop.Desktop).
type Desktop struct {
	files
	tray    *tray
	dialogs dialogs.Zenity
	shares  *shares
}

var _ desktop.Desktop = (*Desktop)(nil)

// NewDesktop is this Mac, with `title` - the helper's name - on every
// dialog, and `icons` in the menu bar. Every question's buttons are the
// ones its text names (NameButtons: macOS sizes a button around any
// name, as the zenity program does on Linux), and Add a slicer… picks
// only apps (appsOnly).
func NewDesktop(title string, icons Icons) *Desktop {
	return &Desktop{
		tray:    newTray(icons),
		dialogs: dialogs.Zenity{Title: title, NameButtons: true, Programs: appsOnly},
		shares:  &shares{},
	}
}

// appsOnly is the file type Add a slicer…'s picker offers: apps, macOS's
// own type for them, every other file greyed out. A file refused after it
// was picked is said in a notification, which macOS shows only once the
// person has allowed the helper's, so it is better never picked.
var appsOnly = []string{"com.apple.application-bundle"}

func (d *Desktop) Tray() desktop.Tray         { return d.tray }
func (d *Desktop) Dialogs() desktop.Dialogs   { return d.dialogs }
func (d *Desktop) Platform() desktop.Platform { return Mac }
func (d *Desktop) Paths() opener.Paths        { return paths{} }

// SetBringToFront does nothing: macOS brings what it opens forward by
// itself (Mac.BringToFront).
func (d *Desktop) SetBringToFront(on bool) {}

func (d *Desktop) ListenForQuit(quit func()) (func(), error) { return ListenForQuit(quit) }

// ProgramName is an app's name without .app, or a program file's name,
// for Add a slicer's question of what it is called (appName).
func (d *Desktop) ProgramName(program string) string { return appName(program) }

// CheckLibrary counts how many of the server's sample folders are under
// the folder the person picked, by asking only whether each is there.
func (d *Desktop) CheckLibrary(ctx context.Context, folder string, samples [][]string) library.Match {
	return checkFolder(ctx, folder, samples)
}
