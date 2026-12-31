//go:build linux

// The OmniChest 3D helper on a Linux desktop: the same program as on Windows
// - internal/app - on internal/linuxdesk. It is downloaded from the Computers page,
// marked as a program, and run; on that first run it installs itself for this
// user, then pairs with the server and waits for work, like the Windows one.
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
	"omnichest3d/helper/internal/linuxdesk"
	"omnichest3d/helper/internal/logfile"
)

// Set with -ldflags -X when it is built.
var (
	version   = "dev"
	buildTime = ""
)

// The tray's pictures, the same as Windows' (tools/helper_icons.py), at
// the size a panel scales from, and the larger one the menu entry shows.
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
	//go:embed winres/icon-256.png
	iconLarge []byte
)

const (
	logSize      = 1 << 20
	logsKept     = 2
	crashLogSize = 256 << 10
	quitWait     = 15 * time.Second
	// trayWait is how long a start at login waits for the desktop's tray
	// to come up before saying there is none; installWait is how long a
	// first run from the download waits, the desktop long since up.
	trayWait    = 30 * time.Second
	installWait = 5 * time.Second
)

var ask = dialogs.Zenity{Title: app.Title, NameButtons: true}

func main() {
	runtime.LockOSThread()

	buildinfo.Version, buildinfo.BuildTime = version, buildTime
	uninstall := flag.Bool("uninstall", false, "remove the helper from this computer")
	flag.Parse()

	store, logger, closeLog := open()
	defer closeLog()

	if !linuxdesk.HasDialogs() {
		logger.Error("no dialog program: zenity, qarma or matedialog is needed")
		linuxdesk.NotifyAlone(app.Title, "The helper needs zenity to show its windows. "+
			"Install it (sudo apt install zenity), then start the helper again.")
		return
	}
	desk := linuxdesk.NewDesktop(app.Title, linuxdesk.Icons{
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
	claim, taken, err := linuxdesk.ClaimSingleInstance()
	if err != nil {
		logger.Warn("could not check whether the helper is already running", "error", err)
	}
	defer claim.Release()

	this := install.Build{Version: version, Time: buildinfo.Time()}
	target := linuxdesk.InstalledProgram()
	action := install.Decide(exe, target, install.Installed(store.Dir(), target), this, taken)
	logger.Info("started", "version", version, "from", exe, "action", action, "already_running", taken)
	if why := linuxdesk.NoScreen(); why != "" {
		logger.Warn("this helper has no screen to open anything on", "why", why)
	}

	switch action {
	case install.Run:
		if !linuxdesk.WaitForTray(trayWait) {
			noTray(logger)
			return
		}
		if err := app.Run(store, logger, desk); err != nil {
			logger.Error("the helper stopped", "error", err)
			ask.Error("The OmniChest 3D helper could not start:\n\n" + err.Error())
		}
	case install.AlreadyRunning:
		ask.Info("The OmniChest 3D helper is already running.\n\nIts icon is in the top bar or panel.")
	case install.StartInstalled:
		startInstalled(logger)
	case install.Install, install.Update, install.Downgrade:
		claim.Release()
		// Asked before anything is installed, so a desktop with no tray is
		// not left with a helper that starts at every login only to say so.
		if !linuxdesk.WaitForTray(installWait) {
			noTray(logger)
			return
		}
		if setUp(desk, exe, action, this, store, logger) {
			startInstalled(logger)
		}
	}
}

// noTray says the desktop shows no tray icons, and where the helper is
// tested.
func noTray(logger *slog.Logger) {
	logger.Error("this desktop shows no tray icons")
	ask.Error("This desktop shows no tray icons, so the helper has nowhere to sit.\n\n" +
		"The OmniChest 3D helper is tested on Ubuntu's GNOME and KDE Plasma.")
}

// open makes the helper's folder, its log and its settings store.
func open() (*config.Store, *slog.Logger, func()) {
	dir := linuxdesk.DataDir()
	logger := slog.New(slog.NewTextHandler(os.Stderr, nil))
	closeLog := func() {}
	if err := os.MkdirAll(dir, 0o700); err == nil {
		if writer, err := logfile.Open(filepath.Join(dir, "helper.log"), logSize, logsKept); err == nil {
			logger = slog.New(slog.NewTextHandler(writer, &slog.HandlerOptions{Level: slog.LevelInfo}))
			closeLog = func() { _ = writer.Close() }
		}
	}
	slog.SetDefault(logger)
	// A program started from the menu has nowhere to put a panic, so it
	// goes in a file beside the log, as on Windows.
	if crash, err := logfile.OpenCrashFile(filepath.Join(dir, "helper-crash.log"), crashLogSize); err == nil {
		_ = debug.SetCrashOutput(crash, debug.CrashOptions{})
		_ = crash.Close()
	}
	// The key unsealed, in a file only this user can read.
	store, err := config.Open(dir, linuxdesk.Secrets{})
	if err != nil {
		logger.Error("the helper's folder could not be opened", "error", err, "folder", dir)
		ask.Error("The helper could not use its own settings folder:\n\n" + err.Error())
		os.Exit(1)
	}
	return store, logger, closeLog
}

// setUp installs this copy for the current user, in their own data
// folder, with no administrator rights and no package.
func setUp(desk *linuxdesk.Desktop, exe string, action install.Action, this install.Build, store *config.Store, logger *slog.Logger) bool {
	question := "Install the OmniChest 3D helper on this computer?\n\n" +
		"It starts when you log in and sits in the top bar or panel, and its entry " +
		"among your applications starts it again after Quit.\n\nOK - install it.\nCancel - do nothing."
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
	if !ask.Question(question) {
		return false
	}

	if linuxdesk.AskRunningToQuit() {
		logger.Info("waiting for the running helper to stop")
		linuxdesk.WaitForExit(quitWait)
	}
	target := linuxdesk.InstalledProgram()
	if err := linuxdesk.InstallProgram(exe); err != nil {
		logger.Error("the helper could not be installed", "error", err, "to", target)
		ask.Error("The helper could not be installed:\n\n" + err.Error())
		return false
	}
	if err := linuxdesk.WriteIcon(iconLarge); err != nil {
		logger.Warn("could not write the helper's icon", "error", err)
	}
	if err := install.WriteInstalled(store.Dir(), this); err != nil {
		logger.Warn("could not record what was installed", "error", err)
	}
	// Only a first install, as on Windows: an update must not turn it back
	// on for someone who turned it off.
	if install.SetsStartup(action) {
		if err := desk.SetRunAtLogin(target, true); err != nil {
			logger.Warn("could not make the helper start at login", "error", err)
		}
	}
	// On every install and update, so the entry always starts this copy.
	if err := desk.WriteMenuEntry(target); err != nil {
		logger.Warn("could not add the helper to the applications", "error", err)
	}
	logger.Info("installed", "version", this.Version, "to", target)
	return true
}

func startInstalled(logger *slog.Logger) {
	target := linuxdesk.InstalledProgram()
	if err := (linuxdesk.Desktop{}).Launch(target, nil, linuxdesk.InstallDir()); err != nil {
		logger.Error("the installed helper could not be started", "error", err, "program", target)
		ask.Error("The helper was installed, but could not be started:\n\n" + err.Error())
		return
	}
	logger.Info("the installed helper was started", "program", target)
}

// runUninstall is --uninstall: what "Remove from this computer…" runs. It
// also revokes this computer's key, so the entry on the Computers page goes
// away with it.
func runUninstall(store *config.Store, logger *slog.Logger) {
	if !ask.Question("Remove the OmniChest 3D helper from this computer?\n\n" +
		"This computer will also be unpaired from the server.\n\n" +
		"OK - remove it.\nCancel - keep it.") {
		return
	}
	if linuxdesk.AskRunningToQuit() {
		linuxdesk.WaitForExit(quitWait)
	}
	revoked := app.RevokeOnRemoval(store, logger)
	if err := store.RemoveAll(); err != nil {
		logger.Warn("the settings folder could not be removed", "error", err)
	}
	if err := linuxdesk.RemoveInstalled(); err != nil {
		logger.Warn("some of what was installed could not be removed", "error", err)
	}
	message := "The OmniChest 3D helper has been removed."
	if !revoked {
		message += "\n\nThe server could not be reached, so this computer is still listed there. Revoke it on the Computers page."
	}
	ask.Info(message)
}
