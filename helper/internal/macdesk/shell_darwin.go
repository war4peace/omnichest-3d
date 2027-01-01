//go:build darwin

package macdesk

import (
	"errors"
	"fmt"
	"log/slog"
	"os"
	"time"

	"omnichest3d/helper/internal/slicers"
)

// Starting programs, opening pages, and showing files in Finder, through macOS's
// `open` (measured). Every program is started from an argument list, never
// through a shell, so nothing in a file name can be read as a command.

// openProgram is macOS's own, by its full path, so nothing on the PATH
// can stand in for it.
const openProgram = "/usr/bin/open"

// start runs a program on its own, answering for itself to macOS's
// privacy questions (spawn): so a slicer handed a model on a share is
// asked whether it may read it, never the helper.
func start(program string, args []string, dir string) error {
	return spawn(program, args, dir)
}

// Launch starts a program (opener.Launcher): an app added by hand
// through macOS, with `args` as the files it is to open, which hands them
// to the copy already running (appArgs); any other program as itself.
func (Desktop) Launch(program string, args []string, dir string) error {
	run, runArgs := program, args
	if isApp(program) {
		handed, err := appArgs(program, args)
		if err != nil {
			return err
		}
		if why := cannotHandOver(appName(program), program, args); why != "" {
			return errors.New(why)
		}
		run, runArgs = openProgram, handed
	}
	if err := start(run, runArgs, dir); err != nil {
		return err
	}
	slog.Info("started a program", "program", program, "files", len(args))
	return nil
}

// errNoStore: a Mac has no Microsoft Store, so nothing found here has an
// app id to start it by.
var errNoStore = errors.New("this computer has no Microsoft Store")

// Activate is the Store's way to start a program, which a Mac has not.
func (Desktop) Activate(appID string, args []string) error { return errNoStore }

// StartSandboxed starts a slicer found as an app with `files`, all of them
// in one start, so ten ticked models are one (openArgs). `args`, the
// recipe's own for Windows, are left out: PrusaSlicer's app shows a sliced
// file in its G-code Viewer without being told.
func (Desktop) StartSandboxed(slicer slicers.Slicer, args, files []string) error {
	runArgs, err := openArgs(slicer.Sandbox, slicer.Program, files)
	if err != nil {
		return err
	}
	if why := cannotHandOver(slicer.Name, slicer.Program, files); why != "" {
		return errors.New(why)
	}
	if err := start(openProgram, runArgs, ""); err != nil {
		return err
	}
	slog.Info("started an app", "app", slicer.Program, "files", len(files))
	return nil
}

// OpenURL opens a page in the person's browser.
func (Desktop) OpenURL(address string) error {
	if !openableURL(address) {
		return fmt.Errorf("refusing to open %q", address)
	}
	return start(openProgram, []string{address}, "")
}

// OpenFolder shows a folder in Finder: the helper's log folder, and a
// pack's, when the server asks. A path that is not a folder is refused,
// so a file that took a folder's place is never opened; and a folder
// macOS would start as an app (Name.app) is shown selected in the folder
// it is in, never opened, since opening it would run it.
func (Desktop) OpenFolder(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("%s is not a folder", path)
	}
	args := []string{path}
	if isApp(path) {
		args = []string{"-R", path}
	}
	if err := start(openProgram, args, ""); err != nil {
		return err
	}
	slog.Info("opened a folder", "path", path)
	return nil
}

// ShowFile shows a model's file selected in its folder, Its folder:
// `open -R` only ever selects, so nothing is opened or run.
func (Desktop) ShowFile(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return fmt.Errorf("%s is not a file", path)
	}
	if err := start(openProgram, []string{"-R", path}, ""); err != nil {
		return err
	}
	slog.Info("showed a file in its folder", "path", path)
	return nil
}

// documentWait is how long `open` is given to fail before a document counts
// as opened: it ends at once when no app opens the file.
const documentWait = 3 * time.Second

// OpenDocument opens a document in the Mac's default app for it
// (opener.Launcher).
func (Desktop) OpenDocument(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return fmt.Errorf("%s is not a file", path)
	}
	how, err := spawnWatched(openProgram, []string{path}, "")
	if err != nil {
		return err
	}
	select {
	case err := <-how:
		if err != nil {
			return fmt.Errorf("macOS found no app that opens the file (open: %w)", err)
		}
	case <-time.After(documentWait):
	}
	slog.Info("opened a document", "path", path)
	return nil
}

// StartApp starts the app at `bundle` as a new copy, even while another
// copy of the same app runs: the installer starting the installed copy,
// while it still runs from the download itself.
func StartApp(bundle string) error {
	return start(openProgram, []string{"-n", bundle}, "")
}
