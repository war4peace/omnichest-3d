//go:build darwin

// The OmniChest 3D helper on a Mac: the same program as on Windows and
// Linux - internal/app - on internal/macdesk. It is an app, OmniChest 3D
// Helper.app, downloaded from the Computers page as a zip that Safari unpacks; on
// its first start it installs itself in the person's own Applications
// folder, then pairs with the server and waits for work, like the other
// two.
package main

import (
	_ "embed"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"time"

	"omnichest3d/helper/internal/app"
	"omnichest3d/helper/internal/buildinfo"
	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/dialogs"
	"omnichest3d/helper/internal/install"
	"omnichest3d/helper/internal/logfile"
	"omnichest3d/helper/internal/macdesk"
)

// Set with -ldflags -X when it is built.
var (
	version   = "dev"
	buildTime = ""
)

// The menu bar's pictures, the same as Windows' (tools/helper_icons.py),
// at a size the menu bar's 16 points take sharply on any screen.
var (
	//go:embed winres/icon-64.png
	iconNormal []byte
	//go:embed winres/icon-attention-64.png
	iconAttention []byte
	//go:embed winres/icon-busy-64.png
	iconBusy []byte
	//go:embed winres/icon-printing-64.png
	iconPrinting []byte
	//go:embed winres/icon-busy-printing-64.png
	iconBusyPrinting []byte
	//go:embed winres/icon-warning-64.png
	iconWarning []byte
	//go:embed winres/icon-busy-warning-64.png
	iconBusyWarning []byte
	//go:embed winres/icon-printing-warning-64.png
	iconPrintingWarning []byte
	//go:embed winres/icon-busy-printing-warning-64.png
	iconBusyPrintingWarning []byte
)

const (
	logSize      = 1 << 20
	logsKept     = 2
	crashLogSize = 256 << 10
	quitWait     = 15 * time.Second
)

// The buttons are the ones each question's text names, as on the
// desktop's own dialogs (macdesk.NewDesktop).
var ask = dialogs.Zenity{Title: app.Title, NameButtons: true}

// The menu bar belongs to the program's first thread, so main is kept on
// it from the start.
func init() { runtime.LockOSThread() }

func main() {
	buildinfo.Version, buildinfo.BuildTime = version, buildTime
	uninstall := flag.Bool("uninstall", false, "remove the helper from this Mac")
	update := flag.Bool("update", false, "install the update the running helper fetched and asked about")
	flag.Parse()

	store, logger, closeLog := open()
	defer closeLog()

	desk := macdesk.NewDesktop(app.Title, macdesk.Icons{
		desktop.IconNormal:              iconNormal,
		desktop.IconAttention:           iconAttention,
		desktop.IconBusy:                iconBusy,
		desktop.IconPrinting:            iconPrinting,
		desktop.IconBusyPrinting:        iconBusyPrinting,
		desktop.IconWarning:             iconWarning,
		desktop.IconBusyWarning:         iconBusyWarning,
		desktop.IconPrintingWarning:     iconPrintingWarning,
		desktop.IconBusyPrintingWarning: iconBusyPrintingWarning,
	})

	if *uninstall {
		runUninstall(store, logger)
		return
	}

	exe, err := os.Executable()
	if err != nil {
		logger.Error("this program's own path could not be found", "error", err)
		return
	}
	if _, ok := macdesk.BundleOf(exe); !ok {
		logger.Error("the helper was started outside its app", "from", exe)
		ask.Error("The OmniChest 3D helper runs as an app, " + macdesk.BundleName + ".\n\nStart it by opening the app.")
		return
	}
	claim, taken, err := macdesk.ClaimSingleInstance()
	if err != nil {
		logger.Warn("could not check whether the helper is already running", "error", err)
	}
	defer claim.Release()

	this := install.Build{Version: version, Time: buildinfo.Time()}
	target := macdesk.InstalledProgram()
	action := install.Decide(exe, target, install.Installed(store.Dir(), target), this, taken)
	logger.Info("started", "version", version, "from", exe, "action", action, "already_running", taken)

	// The update the running helper fetched, from its own folder: its
	// question was asked there, so this copy does not ask it again.
	asked := *update && macdesk.IsFetchedUpdate(exe)

	switch action {
	case install.Run:
		// What a fetched update left, once it is installed.
		if err := macdesk.ForgetFetchedUpdate(); err != nil {
			logger.Warn("a fetched update's folder could not be removed", "error", err)
		}
		desk.TakeLoginRequest()
		desk.ReopenShares(openedFolders(store, logger))
		if err := app.Run(store, logger, desk); err != nil {
			logger.Error("the helper stopped", "error", err)
			ask.Error("The OmniChest 3D helper could not start:\n\n" + err.Error())
		}
	case install.AlreadyRunning:
		ask.Info("The OmniChest 3D helper is already running.\n\nIts icon is in the menu bar.")
	case install.StartInstalled:
		startInstalled(logger)
	case install.Install, install.Update, install.Downgrade:
		claim.Release()
		if setUp(exe, action, this, store, logger, asked) {
			startInstalled(logger)
		}
	}
}

// openedFolders are the folders this Mac has for the server's, whose
// shares the helper opens again as it starts (macdesk.ReopenShares): a Mac
// closes every share at a restart, where Windows reconnects a mapped drive
// at sign-in.
func openedFolders(store *config.Store, logger *slog.Logger) []string {
	cfg, err := store.Load()
	if err != nil {
		logger.Warn("the settings could not be read for the libraries' shares", "error", err)
		return nil
	}
	return cfg.Folders()
}

// open makes the helper's folder, its log and its settings store.
func open() (*config.Store, *slog.Logger, func()) {
	dir := macdesk.DataDir()
	logger := slog.New(slog.NewTextHandler(os.Stderr, nil))
	closeLog := func() {}
	if err := os.MkdirAll(dir, 0o700); err == nil {
		if writer, err := logfile.Open(filepath.Join(dir, "helper.log"), logSize, logsKept); err == nil {
			logger = slog.New(slog.NewTextHandler(writer, &slog.HandlerOptions{Level: slog.LevelInfo}))
			closeLog = func() { _ = writer.Close() }
		}
	}
	slog.SetDefault(logger)
	// An app started from Finder has nowhere to put a panic, so it goes
	// in a file beside the log, as on Windows and Linux.
	if crash, err := logfile.OpenCrashFile(filepath.Join(dir, "helper-crash.log"), crashLogSize); err == nil {
		_ = debug.SetCrashOutput(crash, debug.CrashOptions{})
		_ = crash.Close()
	}
	// The key unsealed, in a file only this person can read.
	store, err := config.Open(dir, macdesk.Secrets{})
	if err != nil {
		logger.Error("the helper's folder could not be opened", "error", err, "folder", dir)
		ask.Error("The helper could not use its own settings folder:\n\n" + err.Error())
		os.Exit(1)
	}
	return store, logger, closeLog
}

// setUp installs this copy for the current person, in their own
// Applications folder, with no administrator and no installer. `asked`
// is an update the running helper fetched and asked about already: only
// an update goes ahead without asking again, never a first install or a
// downgrade.
func setUp(exe string, action install.Action, this install.Build, store *config.Store, logger *slog.Logger, asked bool) bool {
	question := "Install the OmniChest 3D helper on this Mac?\n\n" +
		"It goes in the Applications folder of your home folder, starts when you log in " +
		"and sits in the menu bar. Opening it from that folder starts it again after Quit.\n\n" +
		"OK - install it.\nCancel - do nothing."
	switch action {
	case install.Update:
		question = fmt.Sprintf("Update the OmniChest 3D helper to %s?", this.Version)
	case install.Downgrade:
		was := ""
		if installed := install.ReadInstalled(store.Dir()); installed != nil {
			was = installed.Version
		}
		question = fmt.Sprintf("This copy (%s) is older than the one installed (%s).\n\nReplace it anyway?", this.Version, was)
	}
	if asked && action == install.Update {
		logger.Info("installing the update the running helper fetched", "version", this.Version)
	} else if !ask.Question(question) {
		return false
	}

	if macdesk.AskRunningToQuit() {
		logger.Info("waiting for the running helper to stop")
		macdesk.WaitForExit(quitWait)
	}
	target := macdesk.InstalledApp()
	if err := macdesk.InstallApp(exe); err != nil {
		logger.Error("the helper could not be installed", "error", err, "to", target)
		ask.Error("The helper could not be installed:\n\n" + err.Error())
		return false
	}
	if err := install.WriteInstalled(store.Dir(), this); err != nil {
		logger.Warn("could not record what was installed", "error", err)
	}
	// Only a first install, as on Windows: an update must not turn it back
	// on for someone who turned it off. The installed copy makes itself a
	// login item when it starts: macOS makes one only for the app that
	// asks.
	if install.SetsStartup(action) {
		if err := macdesk.RequestLoginAtFirstStart(); err != nil {
			logger.Warn("could not ask for the helper to start at login", "error", err)
		}
	}
	logger.Info("installed", "version", this.Version, "to", target)
	return true
}

func startInstalled(logger *slog.Logger) {
	target := macdesk.InstalledApp()
	if err := macdesk.StartApp(target); err != nil {
		logger.Error("the installed helper could not be started", "error", err, "app", target)
		ask.Error("The helper was installed, but could not be started:\n\n" + err.Error())
		return
	}
	logger.Info("the installed helper was started", "app", target)
}

// runUninstall is --uninstall: what "Remove from this computer…" runs. It
// also revokes this computer's key, so the entry on the Computers page goes
// away with it.
func runUninstall(store *config.Store, logger *slog.Logger) {
	if !ask.Question("Remove the OmniChest 3D helper from this Mac?\n\n" +
		"This Mac will also be unpaired from the server.\n\n" +
		"OK - remove it.\nCancel - keep it.") {
		return
	}
	if macdesk.AskRunningToQuit() {
		macdesk.WaitForExit(quitWait)
	}
	revoked := app.RevokeOnRemoval(store, logger)
	if err := store.RemoveAll(); err != nil {
		logger.Warn("the settings folder could not be removed", "error", err)
	}
	if err := macdesk.RemoveInstalled(); err != nil {
		logger.Warn("some of what was installed could not be removed", "error", err)
	}
	message := "The OmniChest 3D helper has been removed."
	if !revoked {
		message += "\n\nThe server could not be reached, so this Mac is still listed there. Revoke it on the Computers page."
	}
	ask.Info(message)
}
