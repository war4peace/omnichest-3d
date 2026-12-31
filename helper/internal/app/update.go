package app

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"

	"omnichest3d/helper/internal/protocol"
)

// The helper fetching its own update, on a desktop that installs one
// (desktop.Platform.UpdatesItself): a Mac. A Mac marks what a browser
// downloads, and a marked app brings macOS's six steps up again, at every
// update, where a copy the helper writes itself is not marked and starts with
// no question (measured). So "Update available" fetches the build the server
// offers, with the key, holds it to the size and SHA-256 the server's wait
// answer gave, and hands it to the desktop, which starts it; the new copy then
// replaces this one as a downloaded one does. Windows and Linux open My
// computers.

// updateItself is "Update available" on such a desktop.
func (a *App) updateItself() {
	offered := a.offeredHelper()
	version := newerOffered(offered, thisBuild())
	if version == "" {
		return
	}
	if !offered.Fetchable() {
		// A server from before says no hash to hold a download to: the
		// update is on the Computers page, as everywhere else.
		a.log.Info("the server does not say the offered helper's hash; opening the Computers page", "version", version)
		a.openComputers()
		return
	}
	if !a.ask.Question("Update the OmniChest 3D helper to " + version + "?\n\n" +
		"It is fetched from the server, and the helper starts again once it is installed.") {
		return
	}
	// Fetched, started and removed as one write to the settings folder: a
	// Quit cuts the fetch, and Run waits for its file to be removed before
	// it returns and the program ends. Before, a Quit during the download
	// left that file in two of three, and nothing removed it afterwards. A
	// copy fetched as the person quit is not started. The dialogs are
	// outside, so that a Quit never waits for the person.
	fetched := false
	err := a.write(func() error {
		archive, err := a.fetchUpdate(offered)
		if err != nil {
			return err
		}
		defer os.Remove(archive)
		if a.quitting() {
			return errEnded
		}
		fetched = true
		return a.desk.StartUpdate(archive)
	})
	if err != nil && (errors.Is(err, errEnded) || a.quitting()) {
		// The person quit: the update is offered again at the next start.
		a.log.Info("the update was not fetched: the helper has ended", "version", version)
		return
	}
	if err != nil && !fetched {
		a.log.Error("the update was not fetched", "version", version, "error", err)
		var wrong *protocol.NotOfferedError
		if errors.As(err, &wrong) {
			a.ask.Error("The update was not installed: " + wrong.Why +
				", so it is not the helper the server offers.\n\nThis helper goes on as it is.")
			return
		}
		a.ask.Error("The update could not be fetched from the server:\n\n" + err.Error() +
			"\n\nThis helper goes on as it is. Choose Update available in the menu to try again.")
		return
	}
	if err != nil {
		a.log.Error("the fetched update could not be started", "version", version, "error", err)
		a.ask.Error("The update was fetched, but could not be started:\n\n" + err.Error() +
			"\n\nThis helper goes on as it is.")
		return
	}
	// The new copy asks this one to quit once it is ready to install.
	a.log.Info("the fetched update was started, to replace this copy", "version", version)
}

// quitting says whether the person has quit the helper.
func (a *App) quitting() bool {
	select {
	case <-a.tray.Quitting():
		return true
	default:
		return false
	}
}

// downloadPattern names a fetch's file in the settings folder.
const downloadPattern = "update-*.download"

// fetchUpdate downloads `offered` into a file of its own in the helper's
// settings folder, which only this person can read, and returns its path
// once it is the helper offered; nothing is left behind when it is not.
func (a *App) fetchUpdate(offered protocol.Shipped) (string, error) {
	file, err := os.CreateTemp(a.store.Dir(), downloadPattern)
	if err != nil {
		return "", err
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		select {
		case <-a.tray.Quitting():
			cancel()
		case <-ctx.Done():
		}
	}()
	a.log.Info("fetching the update", "version", offered.Version, "size", offered.Size)
	err = a.currentClient().FetchHelper(ctx, offered, file)
	if closed := file.Close(); err == nil {
		err = closed
	}
	if err != nil {
		_ = os.Remove(file.Name())
		return "", err
	}
	return file.Name(), nil
}

// forgetCutDownloads removes what a fetch cut short left in the settings
// folder: one the program could not wait for, at a logout, a restart or
// a power cut during the download. Nothing else removes it, and it holds
// a whole helper. Done as the helper starts, before anything can fetch,
// as macdesk.ForgetFetchedUpdate removes what a fetched update left.
func forgetCutDownloads(dir string, log *slog.Logger) {
	left, err := filepath.Glob(filepath.Join(dir, downloadPattern))
	if err != nil {
		return
	}
	for _, path := range left {
		if err := os.Remove(path); err != nil {
			log.Warn("a cut update download could not be removed", "path", path, "error", err)
			continue
		}
		log.Info("removed a cut update download", "path", path)
	}
}
