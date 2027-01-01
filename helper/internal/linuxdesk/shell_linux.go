//go:build linux

package linuxdesk

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"omnichest3d/helper/internal/slicers"
)

// Starting programs, opening pages, and showing files in the file
// manager. Every program is started from an argument list, never through
// a shell, so nothing in a file name can be read as a command.

// start runs a program on its own: in a session of its own, so it
// outlives the helper and a signal to the helper is not one to it, and
// waited for off to the side, so it is not left a zombie when it ends.
func start(program string, args []string, dir string) error {
	cmd := exec.Command(program, args...)
	cmd.Dir = dir
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	go func() { _ = cmd.Wait() }()
	return nil
}

// Launch starts a slicer (opener.Launcher).
func (Desktop) Launch(program string, args []string, dir string) error {
	if err := start(program, args, dir); err != nil {
		return err
	}
	slog.Info("started a program", "program", program)
	return nil
}

// errNoStore: Linux has no Microsoft Store, so nothing found here has an
// app id to start it by.
var errNoStore = errors.New("this computer has no Microsoft Store")

// Activate is the Store's way to start a program, which Linux has not.
func (Desktop) Activate(appID string, args []string) error { return errNoStore }

// StartSandboxed starts a Flatpak or a Snap slicer (opener.Launcher): a
// Flatpak by its id, each file handed in through the document portal
// (flatpakArgs); a Snap only once it is clear it can read every file,
// asked of snap each time, so a connection made since counts at once
// (snapRefusal).
func (Desktop) StartSandboxed(slicer slicers.Slicer, args, files []string) error {
	switch slicer.Sandbox {
	case slicers.SandboxFlatpak:
		if err := start("flatpak", flatpakArgs(slicer.AppID, args, files), home()); err != nil {
			return err
		}
	case slicers.SandboxSnap:
		var plugs map[string]bool
		if out, err := output("snap", "connections", slicer.AppID); err == nil {
			plugs = connectedPlugs(out, slicer.AppID)
		}
		if why := snapRefusal(slicer.Name, slicer.AppID, files, home(), os.Getuid(), plugs); why != "" {
			return errors.New(why)
		}
		if err := start(slicer.Program, append(append([]string{}, args...), files...), home()); err != nil {
			return err
		}
	default:
		return fmt.Errorf("%s runs in a sandbox this helper does not know (%s)", slicer.Name, slicer.Sandbox)
	}
	slog.Info("started a sandboxed program", "sandbox", slicer.Sandbox, "id", slicer.AppID)
	return nil
}

// openableURL is the rule OpenURL keeps, as on Windows: http and https
// only, and only something that parses as an address.
func openableURL(raw string) bool {
	parsed, err := url.Parse(raw)
	return err == nil && (parsed.Scheme == "http" || parsed.Scheme == "https") && parsed.Host != ""
}

// OpenURL opens a page in the person's browser, through xdg-open, which
// hands it to whatever the desktop calls its browser.
func (Desktop) OpenURL(address string) error {
	if !openableURL(address) {
		return fmt.Errorf("refusing to open %q", address)
	}
	return openWith(address, "xdg-open", address)
}

// openWith runs one of the desktop's openers, xdg-open, for `what` (a
// page's address, a folder), as start runs a program, and logs it when
// it fails or has not ended after openerSlow. xdg-open hands the page or
// the folder on and ends, so how it ends says whether anything opened.
// It was started and left alone, and a helper started outside the
// desktop session, with no screen to open on, was clicked to open My
// computers twice on the Linux test desktop and nothing happened, its
// log silent: each xdg-open there waited on `gio open` and was still
// waiting eleven minutes later, so failing is not the only way nothing
// opens. What it says on its error output is kept, the first saidKept
// bytes, and the rest read and dropped for as long as anything it
// started holds that output, so a browser it starts never writes into a
// closed pipe.
func openWith(what, program string, args ...string) error {
	_, err := watchOpener(what, program, args...)
	return err
}

// watchOpener is openWith for a caller that wants to know how the opener
// ended: nil, or what went wrong, once it has.
func watchOpener(what, program string, args ...string) (<-chan error, error) {
	reader, writer, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(program, args...)
	cmd.Stderr = writer
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	err = cmd.Start()
	writer.Close()
	if err != nil {
		reader.Close()
		return nil, err
	}
	how := make(chan error, 1)
	said := &saidBuffer{}
	drained := make(chan struct{})
	go func() {
		_, _ = io.Copy(said, reader)
		reader.Close()
		close(drained)
	}()
	ended, slow := make(chan struct{}), openerSlow
	go func() {
		select {
		case <-ended:
		case <-time.After(slow):
			fields := []any{"what", what, "program", program, "waited", slow}
			if why := NoScreen(); why != "" {
				fields = append(fields, "no_screen", why)
			}
			slog.Warn("it has not opened yet: the opener has not ended", fields...)
		}
	}()
	go func() {
		err := cmd.Wait()
		close(ended)
		how <- err
		if err == nil {
			return
		}
		// What it said is in the pipe by the time it ended; a browser it
		// started may hold the pipe open for hours.
		select {
		case <-drained:
		case <-time.After(saidWait):
		}
		fields := []any{"what", what, "program", program, "error", err}
		if text := said.String(); text != "" {
			fields = append(fields, "said", text)
		}
		if why := NoScreen(); why != "" {
			fields = append(fields, "no_screen", why)
		}
		slog.Error("it did not open", fields...)
	}()
	return how, nil
}

// saidKept is how much of an opener's error output is logged, and
// saidWait how long, once it has ended, the rest of what it said is
// waited for.
const (
	saidKept = 2 << 10
	saidWait = 500 * time.Millisecond
)

// openerSlow is how long an opener may take before it is logged as not
// having opened anything yet: xdg-open on GNOME hands a page to the
// browser through gio and ends within a second; one that runs a browser
// itself, on a desktop it does not know, ends when the browser does.
var openerSlow = 15 * time.Second

// saidBuffer keeps the first saidKept bytes written to it and takes the
// rest without keeping them. Safe from two goroutines.
type saidBuffer struct {
	mu   sync.Mutex
	kept bytes.Buffer
}

func (b *saidBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if room := saidKept - b.kept.Len(); room > 0 {
		b.kept.Write(p[:min(room, len(p))])
	}
	return len(p), nil
}

func (b *saidBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return strings.TrimSpace(b.kept.String())
}

// NoScreen says why nothing the helper opens can be shown, or "" when it
// can: neither WAYLAND_DISPLAY nor DISPLAY set, which a helper the desktop
// started (at login, from Files or its menu, by its own update) always
// has, and one started from a terminal outside the session, over SSH,
// has not. It still reaches the session's bus, so its tray and its
// notifications show, and only what it opens does not.
func NoScreen() string {
	if os.Getenv("WAYLAND_DISPLAY") != "" || os.Getenv("DISPLAY") != "" {
		return ""
	}
	return "neither WAYLAND_DISPLAY nor DISPLAY is set: it was started outside the desktop session, " +
		"from a terminal over SSH perhaps, and pages, folders and slicers it opens cannot be shown; " +
		"start it from the desktop instead"
}

func fileURI(path string) string {
	return (&url.URL{Scheme: "file", Path: path}).String()
}

// documentWait is how long an opener is given to fail before a document
// counts as opened: xdg-open ends at once when no program opens the file.
const documentWait = 3 * time.Second

// OpenDocument opens a document in the desktop's default program for it
// (opener.Launcher), which xdg-open knows.
func (Desktop) OpenDocument(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return fmt.Errorf("%s is not a file", path)
	}
	if err := openedWith(path, "xdg-open", path); err != nil {
		return err
	}
	slog.Info("opened a document", "path", path)
	return nil
}

// openedWith is openWith, and a failure within documentWait is the answer.
func openedWith(what, program string, args ...string) error {
	how, err := watchOpener(what, program, args...)
	if err != nil {
		return err
	}
	select {
	case err := <-how:
		if err != nil {
			return fmt.Errorf("the desktop found no program that opens the file (%s: %w)", program, err)
		}
	case <-time.After(documentWait):
	}
	return nil
}

// fileManager asks org.freedesktop.FileManager1 - Files on GNOME, Dolphin
// on Plasma - to show `path`: a folder (ShowFolders) or a file selected in
// its folder (ShowItems), which only ever selects, so nothing is opened
// or run.
func fileManager(method, path string) error {
	conn, err := bus()
	if err != nil {
		return errNoBus
	}
	return conn.Object("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1").
		Call("org.freedesktop.FileManager1."+method, 0, []string{fileURI(path)}, "").Err
}

// OpenFolder shows a folder in the file manager: the helper's log folder,
// and a pack's, when the server asks. A path that is not a folder is
// refused, so a file that took a folder's place is never opened.
func (Desktop) OpenFolder(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("%s is not a folder", path)
	}
	if err := fileManager("ShowFolders", path); err != nil {
		slog.Info("the file manager did not answer; opening the folder with xdg-open", "error", err)
		return openWith(path, "xdg-open", path)
	}
	slog.Info("opened a folder", "path", path)
	return nil
}

// ShowFile shows a model's file selected in its folder: a model's Its
// folder.
func (Desktop) ShowFile(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return fmt.Errorf("%s is not a file", path)
	}
	if err := fileManager("ShowItems", path); err != nil {
		slog.Info("the file manager did not answer; opening the file's folder with xdg-open", "error", err)
		return openWith(filepath.Dir(path), "xdg-open", filepath.Dir(path))
	}
	slog.Info("showed a file in its folder", "path", path)
	return nil
}
