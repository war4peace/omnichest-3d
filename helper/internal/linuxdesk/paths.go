// Package linuxdesk is a Linux desktop as the helper's program logic sees it
// (desktop.Desktop): the tray as a StatusNotifierItem, notifications and one
// copy at a time over the session bus, dialogs through the zenity program, and
// the files a freedesktop.org desktop reads to start a program from its menu
// and at login; the library found among the shares in the mount table
// (mounts.go, search.go); and the slicers found in desktop entries, Flatpak,
// Snap and AppImages, and started each its own way (slicers.go).
//
// The files without a build line hold no calls to the desktop - where
// things live, what the desktop-entry files say, the words - and are
// tested on any machine. The ones with `//go:build linux` make the calls.
package linuxdesk

import (
	"os"
	"path/filepath"
)

const (
	// folderName is the helper's folder under the user's own data and
	// config folders, and the name its desktop entries go by.
	folderName = "omnichest3d-helper"
	// ProgramName is the program's file name, as the Computers page serves it.
	ProgramName = "OmniChest3D-Helper"
	// iconName is the icon written beside the installed program, which
	// the menu entry and the notifications show.
	iconName = "omnichest3d-helper.png"
	// entryName is the desktop entry's file name, the same for the
	// menu's and the one that starts the helper at login, and what
	// notifications name as their desktop-entry.
	entryName = folderName + ".desktop"
)

// home is the user's home folder, or "" when it cannot be found.
func home() string {
	dir, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return dir
}

// xdgDir is an XDG base directory: the variable when it holds an
// absolute path, as the spec requires, and the fallback under the home
// folder otherwise.
func xdgDir(variable, fallback string) string {
	if dir := os.Getenv(variable); filepath.IsAbs(dir) {
		return dir
	}
	return filepath.Join(home(), fallback)
}

func configHome() string { return xdgDir("XDG_CONFIG_HOME", ".config") }
func dataHome() string   { return xdgDir("XDG_DATA_HOME", filepath.Join(".local", "share")) }

// DataDir is where the settings, the key and the log live: the user's
// alone (config.Open makes it 0700, and the key file 0600).
func DataDir() string { return filepath.Join(configHome(), folderName) }

// InstallDir is where the helper installs itself for this user, with no
// administrator rights.
func InstallDir() string { return filepath.Join(dataHome(), folderName) }

// InstalledProgram is the installed copy's full path.
func InstalledProgram() string { return filepath.Join(InstallDir(), ProgramName) }

// IconPath is the installed icon.
func IconPath() string { return filepath.Join(InstallDir(), iconName) }

// MenuEntryPath is the entry that puts the helper in the desktop's list of
// applications, so it can be started again after Quit.
func MenuEntryPath() string { return filepath.Join(dataHome(), "applications", entryName) }

// AutostartPath is the entry that starts the helper at login.
func AutostartPath() string { return filepath.Join(configHome(), "autostart", entryName) }
