//go:build windows

// The OmniChest 3D helper: a tray program that opens library models in
// the slicers installed on this computer (architecture.md, "The helper").
// It is downloaded from the WebUI's Computers page, pairs itself with
// the server there, and then waits for work.
package main

import (
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"strings"
	"time"

	"github.com/ncruces/zenity"

	"omnichest3d/helper/internal/app"
	"omnichest3d/helper/internal/buildinfo"
	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/install"
	"omnichest3d/helper/internal/logfile"
	"omnichest3d/helper/internal/winapi"
)

// Set with -ldflags -X by scripts/build-helper.sh.
var (
	version   = "dev"
	buildTime = ""
)

const (
	logSize      = 1 << 20
	logsKept     = 2
	crashLogSize = 256 << 10
	quitWait     = 15 * time.Second
	removeWait   = 30 * time.Second
	publisher    = "OmniChest 3D"
)

func main() {
	// The tray window belongs to the thread that creates it, and that
	// has to be the same thread for the life of the program.
	runtime.LockOSThread()

	buildinfo.Version, buildinfo.BuildTime = version, buildTime
	uninstall := flag.Bool("uninstall", false, "remove the helper from this computer")
	removeFolder := flag.String("remove-folder", "", "delete a folder once the process named by -wait-pid has ended")
	waitPID := flag.Int("wait-pid", 0, "the process to wait for")
	flag.Parse()

	if *removeFolder != "" {
		removeInstallFolder(*removeFolder, *waitPID)
		return
	}

	store, logger, closeLog := open()
	defer closeLog()

	if *uninstall {
		runUninstall(store, logger)
		return
	}

	exe, err := os.Executable()
	if err != nil {
		logger.Error("this program's own path could not be found", "error", err)
		return
	}
	install.CleanUpOldCopies(winapi.InstallDir())

	claim, taken, err := winapi.ClaimSingleInstance()
	if err != nil {
		logger.Warn("could not check whether the helper is already running", "error", err)
	}
	defer claim.Release()

	this := install.Build{Version: version, Time: buildinfo.Time()}
	action := install.Decide(exe, winapi.InstalledProgram(), install.Installed(store.Dir(), winapi.InstalledProgram()), this, taken)
	logger.Info("started", "version", version, "from", exe, "action", action, "already_running", taken)

	switch action {
	case install.Run:
		if err := winapi.WritePID(store.PIDPath()); err != nil {
			logger.Warn("could not record this process", "error", err)
		}
		if err := app.Run(store, logger, winapi.NewDesktop(app.Title)); err != nil {
			logger.Error("the helper stopped", "error", err)
			_ = zenity.Error("The OmniChest 3D helper could not start:\n\n"+err.Error(), zenity.Title(app.Title))
		}
		_ = os.Remove(store.PIDPath())
	case install.AlreadyRunning:
		_ = zenity.Info("The OmniChest 3D helper is already running.\n\nIts icon is in the notification area, by the clock.",
			zenity.Title(app.Title))
	case install.StartInstalled:
		startInstalled(logger)
	case install.Install, install.Update, install.Downgrade:
		claim.Release()
		if setUp(exe, action, this, store, logger) {
			startInstalled(logger)
		}
	}
}

// open makes the helper's folder, its log and its settings store.
func open() (*config.Store, *slog.Logger, func()) {
	dir := winapi.DataDir()
	logger := slog.New(slog.NewTextHandler(os.Stderr, nil))
	closeLog := func() {}
	if writer, err := logfile.Open(filepath.Join(dir, "helper.log"), logSize, logsKept); err == nil {
		logger = slog.New(slog.NewTextHandler(writer, &slog.HandlerOptions{Level: slog.LevelInfo}))
		closeLog = func() { _ = writer.Close() }
	}
	// The default too, for the few places below internal/app that say what
	// Windows did - bringing a window forward, above all.
	slog.SetDefault(logger)
	// A program with no console has nowhere to put a panic, so it goes in
	// a file beside the log - never the log itself: the runtime keeps its
	// own handle on whatever it is given, and on Windows that handle stops
	// the log from rotating. The runtime holds a duplicate, so this copy
	// is closed straight away.
	if crash, err := logfile.OpenCrashFile(filepath.Join(dir, "helper-crash.log"), crashLogSize); err == nil {
		_ = debug.SetCrashOutput(crash, debug.CrashOptions{})
		_ = crash.Close()
	}
	store, err := config.Open(dir, winapi.Secrets{})
	if err != nil {
		logger.Error("the helper's folder could not be opened", "error", err, "folder", dir)
		_ = zenity.Error("The helper could not use its own settings folder:\n\n"+err.Error(), zenity.Title(app.Title))
		os.Exit(1)
	}
	return store, logger, closeLog
}

// setUp installs this copy for the current user: into their own
// Programs folder, with no administrator rights and no installer.
func setUp(exe string, action install.Action, this install.Build, store *config.Store, logger *slog.Logger) bool {
	question := "Install the OmniChest 3D helper on this computer?\n\n" +
		"It starts with Windows and sits in the notification area, and the Start menu " +
		"starts it again after Quit.\n\nOK - install it.\nCancel - do nothing."
	switch action {
	case install.Update:
		question = fmt.Sprintf("Update the OmniChest 3D helper to %s?", this.Version)
	case install.Downgrade:
		installed := install.ReadInstalled(store.Dir())
		was := ""
		if installed != nil {
			was = installed.Version
		}
		question = fmt.Sprintf("This copy (%s) is older than the one installed (%s).\n\nReplace it anyway?", this.Version, was)
	}
	if err := zenity.Question(question, zenity.Title(app.Title)); err != nil {
		return false
	}

	if winapi.AskRunningToQuit() {
		logger.Info("waiting for the running helper to stop")
		winapi.WaitForExit(winapi.ReadPID(store.PIDPath()), winapi.ProgramName(), quitWait)
	}
	target := winapi.InstalledProgram()
	if err := install.CopyProgram(exe, target); err != nil {
		logger.Error("the helper could not be installed", "error", err, "to", target)
		_ = zenity.Error("The helper could not be installed:\n\n"+err.Error(), zenity.Title(app.Title))
		return false
	}
	if err := install.WriteInstalled(store.Dir(), this); err != nil {
		logger.Warn("could not record what was installed", "error", err)
	}
	// Only a first install: an update used to turn it back on for someone
	// who had turned it off.
	if install.SetsStartup(action) {
		if err := winapi.SetRunAtLogin(target, true); err != nil {
			logger.Warn("could not make the helper start with Windows", "error", err)
		}
	}
	size := uint32(0)
	if info, err := os.Stat(target); err == nil {
		size = uint32(info.Size() / 1024)
	}
	if err := winapi.WriteUninstallEntry(winapi.UninstallEntryValues{
		DisplayName:     app.Title,
		DisplayVersion:  this.Version,
		Publisher:       publisher,
		DisplayIcon:     target,
		InstallLocation: winapi.InstallDir(),
		UninstallString: `"` + target + `" ` + app.UninstallArg,
		EstimatedSizeKB: size,
	}); err != nil {
		logger.Warn("could not add the helper to Settings > Apps", "error", err)
	}
	// Written on every install and update, so a copy installed before
	// there was one gets it with its next update.
	if lnk, err := winapi.StartMenuShortcut(app.Title); err != nil {
		logger.Warn("could not find the Start menu folder", "error", err)
	} else if err := winapi.WriteShortcut(lnk, target, winapi.InstallDir(),
		"Opens OmniChest 3D models in your slicers, straight from the share"); err != nil {
		logger.Warn("could not add the helper to the Start menu", "error", err, "shortcut", lnk)
	}
	logger.Info("installed", "version", this.Version, "to", target)
	return true
}

func startInstalled(logger *slog.Logger) {
	target := winapi.InstalledProgram()
	cmd := exec.Command(target)
	cmd.Dir = winapi.InstallDir()
	if err := cmd.Start(); err != nil {
		logger.Error("the installed helper could not be started", "error", err, "program", target)
		_ = zenity.Error("The helper was installed, but could not be started:\n\n"+err.Error(), zenity.Title(app.Title))
		return
	}
	_ = cmd.Process.Release()
	logger.Info("the installed helper was started", "program", target)
}

// runUninstall is what Settings › Apps runs. It also revokes this
// computer's key, so the entry on the Computers page goes away with it.
func runUninstall(store *config.Store, logger *slog.Logger) {
	if err := zenity.Question(
		"Remove the OmniChest 3D helper from this computer?\n\n"+
			"This computer will also be unpaired from the server.\n\n"+
			"OK - remove it.\nCancel - keep it.",
		zenity.Title(app.Title),
	); err != nil {
		return
	}
	if winapi.AskRunningToQuit() {
		winapi.WaitForExit(winapi.ReadPID(store.PIDPath()), winapi.ProgramName(), quitWait)
	}

	revoked := app.RevokeOnRemoval(store, logger)
	if err := store.RemoveAll(); err != nil {
		logger.Warn("the settings folder could not be removed", "error", err)
	}
	if err := winapi.SetRunAtLogin("", false); err != nil {
		logger.Warn("could not stop the helper starting with Windows", "error", err)
	}
	if err := winapi.RemoveUninstallEntry(); err != nil {
		logger.Warn("could not remove the entry in Settings > Apps", "error", err)
	}
	if lnk, err := winapi.StartMenuShortcut(app.Title); err == nil {
		if err := winapi.RemoveShortcut(lnk); err != nil {
			logger.Warn("could not remove the helper from the Start menu", "error", err, "shortcut", lnk)
		}
	}

	message := "The OmniChest 3D helper has been removed."
	if !revoked {
		message += "\n\nThe server could not be reached, so this computer is still listed there. Revoke it on the Computers page."
	}
	scheduleFolderRemoval(logger)
	_ = zenity.Info(message, zenity.Title(app.Title))
}

// scheduleFolderRemoval deletes the install folder with a copy of this
// program in the temporary folder: a running program cannot delete
// itself.
func scheduleFolderRemoval(logger *slog.Logger) {
	exe, err := os.Executable()
	if err != nil {
		return
	}
	dir := winapi.InstallDir()
	if !strings.EqualFold(filepath.Dir(exe), dir) {
		if err := os.RemoveAll(dir); err != nil {
			logger.Warn("the install folder could not be removed", "error", err)
		}
		return
	}
	copied := filepath.Join(os.TempDir(), fmt.Sprintf("OmniChest3D-Helper-remove-%d.exe", os.Getpid()))
	if err := install.CopyProgram(exe, copied); err != nil {
		logger.Warn("the install folder will have to be removed by hand", "error", err, "folder", dir)
		return
	}
	cmd := exec.Command(copied, "--remove-folder", dir, "--wait-pid", fmt.Sprint(os.Getpid()))
	cmd.Dir = os.TempDir()
	if err := cmd.Start(); err != nil {
		logger.Warn("the install folder will have to be removed by hand", "error", err, "folder", dir)
		return
	}
	_ = cmd.Process.Release()
}

// removeInstallFolder is the temporary copy's only job, and it will do
// it for exactly one folder: the one the helper installed itself into
// (install.MayRemove).
func removeInstallFolder(dir string, pid int) {
	if !install.MayRemove(dir, winapi.InstallDir()) {
		return
	}
	if pid > 0 {
		winapi.WaitForExit(pid, winapi.ProgramName(), quitWait)
	}
	deadline := time.Now().Add(removeWait)
	for {
		if err := os.RemoveAll(dir); err == nil {
			return
		}
		if time.Now().After(deadline) {
			return
		}
		time.Sleep(time.Second)
	}
}
