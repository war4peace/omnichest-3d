//go:build linux

package linuxdesk

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
)

// Installing for this user alone, with no administrator rights: the
// program and its icon in InstallDir, an entry among the desktop's
// applications, and - on a first install - one that starts it at login.

// InstallProgram copies the running program into place. Through a
// temporary file and a rename: a running program's file cannot be
// written over on Linux ("text file busy"), but it can be replaced, and
// the copy still running keeps the old one until it ends.
func InstallProgram(src string) error {
	data, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	return writeFile(InstalledProgram(), data, 0o755)
}

// WriteIcon writes the icon the menu entry and the notifications show.
func WriteIcon(png []byte) error {
	return writeFile(IconPath(), png, 0o644)
}

// WriteMenuEntry puts the helper among the desktop's applications, so
// the app grid or the menu starts it again after Quit.
func (d *Desktop) WriteMenuEntry(program string) error {
	text, err := d.Entry(program).Text(false)
	if err != nil {
		return err
	}
	return writeFile(MenuEntryPath(), []byte(text), 0o644)
}

// RemoveInstalled takes away everything installing put there: both
// entries, then the folder with the program and its icon. A program may
// delete its own file on Linux while it runs, so this needs no copy of
// itself to finish the job, as Windows does.
func RemoveInstalled() error {
	var failed []error
	for _, path := range []string{AutostartPath(), MenuEntryPath()} {
		if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
			failed = append(failed, err)
		}
	}
	dir := InstallDir()
	// Only ever the helper's own folder: never a parent, and never one
	// a broken environment would put somewhere else.
	if filepath.Base(dir) == folderName && filepath.IsAbs(dir) {
		if err := os.RemoveAll(dir); err != nil {
			failed = append(failed, err)
		}
	}
	return errors.Join(failed...)
}
