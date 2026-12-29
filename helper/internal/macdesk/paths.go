// Package macdesk is a Mac as the helper's program logic sees it (desktop.Desktop):
// the tray in the menu bar through fyne.io/systray, which on a Mac is compiled by
// Apple's compiler; dialogs through Apple's scripting tool (internal/dialogs); one
// copy at a time by a lock on a file, and a newer copy's request to quit through a
// socket beside it; the app installed in the person's own Applications folder, and a
// login item of theirs; the library found among the shares in the mount table,
// without reading them, every path spelled as a Mac lists it, and a share opened
// through NetFS, as Finder's Connect to Server does, and again at every start; the
// slicers found by Spotlight and in the Applications folders, and handed models with
// `open -a`; updates fetched by the helper itself; notifications through macOS's own
// notification service, once the person allows them (notify_darwin.go).
//
// The files without a build line hold no calls to the Mac - where things
// live, the words, the path rules, copying an app into place -
// and are tested on any machine, as linuxdesk's are. The ones with
// `//go:build darwin` make the calls; `//go:build unix` ones are tested
// on the Linux server too.
package macdesk

import (
	"os"
	"path/filepath"
	"strings"
)

const (
	// AppName is the app's name, in Finder, in Login Items and in the
	// menu bar's tooltip.
	AppName = "OmniChest 3D Helper"
	// BundleName is the app's folder, which Finder shows as one file.
	BundleName = AppName + ".app"
	// ProgramName is the program inside it. It carries the app's name because
	// macOS's notice that something starts at login can name the program file
	// rather than the app.
	ProgramName = AppName
	// BundleID is the app's identifier, which macOS knows it by.
	BundleID = "org.omnichest3d.helper"
	// lockName and socketName are in the settings folder: holding the
	// lock is being the running helper, and the socket is where a newer
	// copy asks it to quit.
	lockName   = "helper.lock"
	socketName = "helper.sock"
)

// home is the user's home folder, or "" when it cannot be found.
func home() string {
	dir, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return dir
}

// DataDir is where the settings, the key and the log live: the user's
// alone (config.Open makes it 0700, and the key file 0600).
func DataDir() string {
	return filepath.Join(home(), "Library", "Application Support", AppName)
}

// ApplicationsDir is the person's own Applications folder, which needs
// no administrator, and which Spotlight and Launchpad list.
func ApplicationsDir() string { return filepath.Join(home(), "Applications") }

// InstalledApp is the installed app's folder.
func InstalledApp() string { return filepath.Join(ApplicationsDir(), BundleName) }

// InstalledProgram is the program inside the installed app, which the
// installer compares itself with.
func InstalledProgram() string { return ProgramIn(InstalledApp()) }

// ProgramIn is the program inside the app at `bundle`.
func ProgramIn(bundle string) string {
	return filepath.Join(bundle, "Contents", "MacOS", ProgramName)
}

// BundleOf is the app the program at `program` is inside, when it is
// inside one: …/Name.app/Contents/MacOS/program. A downloaded app runs
// from a hidden copy macOS made of it, so this is where the installer
// copies from, wherever that is.
func BundleOf(program string) (string, bool) {
	macOS := filepath.Dir(program)
	contents := filepath.Dir(macOS)
	bundle := filepath.Dir(contents)
	if filepath.Base(macOS) != "MacOS" || filepath.Base(contents) != "Contents" ||
		!strings.HasSuffix(strings.ToLower(bundle), ".app") {
		return "", false
	}
	return bundle, true
}
