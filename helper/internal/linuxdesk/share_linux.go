//go:build linux

package linuxdesk

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/godbus/dbus/v5"

	netshare "omnichest3d/helper/internal/share"
)

// Opening the share a library is on, when the person presses *Open the share*.
// The desktop opens it, with its own sign-in and its own keyring: the helper
// never sees a password. Measured on the test desktop, Ubuntu 26.10:
//
//   - GNOME: `gio open smb://…` fails, "not mounted"; FileManager1's
//     ShowFolders with the smb:// address opens Files on the share, which
//     asks for the password itself and mounts it through gvfs.
//   - Plasma: kio-fuse's mountUrl refuses at once when KIO knows no
//     password, "Operation not permitted", with no dialog. Dolphin on the
//     address asks for one. KIO then keeps it under the user name it was
//     given, so kio-fuse reads the share only by an address that names
//     that user, smb://editor@tower/Software: by the plain address its
//     folder stays "Operation not permitted", even where mountUrl answers
//     with one. Dolphin says the address it went on to, user and all, on
//     the session bus (org.kde.KDirNotify's enteredDirectory, which KDE's
//     own SMB notifier is started from), and the helper takes it from
//     there. A folder counts as open only once it can be listed.

// sharePoll is how often the helper looks whether the share has opened.
const sharePoll = 2 * time.Second

// runtimeDir is the person's runtime folder, /run/user/<uid>, where
// gvfs and kio-fuse put the shares they open.
func runtimeDir() string {
	if dir := os.Getenv("XDG_RUNTIME_DIR"); dir != "" {
		return dir
	}
	return fmt.Sprintf("/run/user/%d", os.Getuid())
}

// onPlasma is whether this is a Plasma session, whose file manager does
// not mount a share for other programs (kio-fuse does). The test desktop
// has GNOME's Files too, which answers FileManager1 even under Plasma, so
// the session decides, not what is installed.
func onPlasma() bool {
	return strings.Contains(strings.ToUpper(os.Getenv("XDG_CURRENT_DESKTOP")), "KDE")
}

// ShareOf is the share a saved folder is on, from its path (shareOf).
func (d *Desktop) ShareOf(folder string) (string, string) {
	return shareOf(runtimeDir(), folder)
}

// StartUpdate is not offered on Linux (Platform.UpdatesItself): its
// update is downloaded from the Computers page.
func (d *Desktop) StartUpdate(string) error {
	return errors.New("the helper does not install its own update on Linux")
}

// OpenShare asks the desktop to open the share at `address`, and waits
// until it is open or ctx ends.
func (d *Desktop) OpenShare(ctx context.Context, address string) (string, error) {
	a, ok := netshare.Parse(address)
	if !ok {
		return "", fmt.Errorf("%q is not a share's address", address)
	}
	if onPlasma() {
		return openThroughKIO(ctx, a)
	}
	return openThroughFiles(ctx, a)
}

// openThroughFiles asks Files to show the share, which mounts it through
// gvfs, asking for a password if it needs one, and waits for its folder.
func openThroughFiles(ctx context.Context, a netshare.Address) (string, error) {
	gvfs := filepath.Join(runtimeDir(), "gvfs")
	look := func() string {
		if folder := gvfsFolderFor(gvfs, listFolders(ctx, gvfs), a); folder != "" && readable(ctx, folder) {
			return folder
		}
		return ""
	}
	if folder := look(); folder != "" {
		return folder, nil
	}
	conn, err := bus()
	if err != nil {
		return "", errNoBus
	}
	err = conn.Object("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1").
		CallWithContext(ctx, "org.freedesktop.FileManager1.ShowFolders", 0, []string{a.URL()}, "").Err
	if err != nil {
		return "", fmt.Errorf("the file manager did not open %s: %w", a.URL(), err)
	}
	slog.Info("asked the file manager to open a share", "share", a.URL())
	return waitFor(ctx, a, func() (string, bool) {
		folder := look()
		return folder, folder != ""
	})
}

// openThroughKIO asks kio-fuse for the share, which opens it at once when
// KIO already knows the password; otherwise Dolphin opens it, asking for
// one, and kio-fuse is asked for the address Dolphin went on to.
func openThroughKIO(ctx context.Context, a netshare.Address) (string, error) {
	if folder, err := kioMount(ctx, a.URL()); err == nil {
		return folder, nil
	} else {
		slog.Info("kio-fuse did not open the share by itself; opening it in the file manager", "share", a.URL(), "error", err)
	}
	conn, err := bus()
	if err != nil {
		return "", errNoBus
	}
	entered := make(chan *dbus.Signal, 32)
	match := []dbus.MatchOption{dbus.WithMatchInterface("org.kde.KDirNotify"), dbus.WithMatchMember("enteredDirectory")}
	if err := conn.AddMatchSignal(match...); err != nil {
		return "", fmt.Errorf("the desktop's file manager cannot be followed: %w", err)
	}
	conn.Signal(entered)
	defer func() {
		conn.RemoveSignal(entered)
		_ = conn.RemoveMatchSignal(match...)
	}()
	if program, err := exec.LookPath("dolphin"); err == nil {
		if err := start(program, []string{"--new-window", a.URL()}, ""); err != nil {
			return "", fmt.Errorf("Dolphin did not start: %w", err)
		}
	} else if err := conn.Object("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1").
		CallWithContext(ctx, "org.freedesktop.FileManager1.ShowFolders", 0, []string{a.URL()}, "").Err; err != nil {
		return "", fmt.Errorf("the file manager did not open %s: %w", a.URL(), err)
	}
	for {
		select {
		case <-ctx.Done():
			return "", fmt.Errorf("%s did not open: %w", a.URL(), ctx.Err())
		case signal := <-entered:
			if signal.Name != "org.kde.KDirNotify.enteredDirectory" || len(signal.Body) == 0 {
				continue
			}
			address, _ := signal.Body[0].(string)
			if !enteredShare(address, a) {
				continue
			}
			if folder, err := kioMount(ctx, address); err == nil {
				slog.Info("the share opened", "share", a.URL(), "folder", folder)
				return folder, nil
			}
		}
	}
}

// kioMount asks kio-fuse to mount the share at `address`, and gives the
// folder it is at, <runtime>/kio-fuse-AbCdEf/smb/editor@tower/Software,
// once that folder can be listed.
func kioMount(ctx context.Context, address string) (string, error) {
	conn, err := bus()
	if err != nil {
		return "", errNoBus
	}
	var folder string
	err = conn.Object("org.kde.KIOFuse", "/org/kde/KIOFuse").
		CallWithContext(ctx, "org.kde.KIOFuse.VFS.mountUrl", 0, address).Store(&folder)
	if err != nil {
		return "", err
	}
	if folder == "" || !readable(ctx, folder) {
		return "", fmt.Errorf("kio-fuse's folder for %s cannot be read", address)
	}
	return folder, nil
}

// readable is whether a folder can be listed, which a share that is not
// really open answers with "Operation not permitted".
func readable(ctx context.Context, folder string) bool {
	answer := make(chan bool, 1)
	go func() {
		_, err := os.ReadDir(folder)
		answer <- err == nil
	}()
	readCtx, cancel := context.WithTimeout(ctx, probeTimeout)
	defer cancel()
	select {
	case ok := <-answer:
		return ok
	case <-readCtx.Done():
		return false
	}
}

// waitFor looks every sharePoll until `opened` finds the share, or ctx
// ends: the person may take a while over the password, or give up.
func waitFor(ctx context.Context, a netshare.Address, opened func() (string, bool)) (string, error) {
	tick := time.NewTicker(sharePoll)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return "", fmt.Errorf("%s did not open: %w", a.URL(), ctx.Err())
		case <-tick.C:
			if folder, ok := opened(); ok {
				slog.Info("the share opened", "share", a.URL(), "folder", folder)
				return folder, nil
			}
		}
	}
}
