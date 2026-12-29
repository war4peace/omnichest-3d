//go:build linux

package linuxdesk

import (
	"context"
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/dialogs"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/slicers"
)

// Icons are the tray's pictures, PNGs, one for each desktop.Icon.
type Icons map[desktop.Icon][]byte

// Desktop is a Linux desktop as the program logic sees it
// (desktop.Desktop).
type Desktop struct {
	files
	tray    *tray
	dialogs dialogs.Zenity
	title   string
}

var _ desktop.Desktop = (*Desktop)(nil)

// NewDesktop is this desktop, with `title` - the helper's name - on every
// dialog and notification, and `icons` in the tray.
func NewDesktop(title string, icons Icons) *Desktop {
	notices := &notifier{appName: title, icon: IconPath(), clicks: map[uint32]func(){}}
	return &Desktop{
		tray:    newTray(icons, notices),
		dialogs: dialogs.Zenity{Title: title, NameButtons: true},
		title:   title,
	}
}

func (d *Desktop) Tray() desktop.Tray         { return d.tray }
func (d *Desktop) Dialogs() desktop.Dialogs   { return d.dialogs }
func (d *Desktop) Platform() desktop.Platform { return platformOn(os.Getenv("XDG_CURRENT_DESKTOP")) }

// Entry is the helper's desktop entry, starting `program`.
func (d *Desktop) Entry(program string) Entry {
	return Entry{
		Name:    d.title,
		Comment: "Opens OmniChest 3D models in your slicers, straight from the share",
		Program: program,
		Icon:    IconPath(),
	}
}

// RunsAtLogin is whether the autostart entry is there and switched on.
func (d *Desktop) RunsAtLogin() bool {
	text, err := os.ReadFile(AutostartPath())
	return err == nil && autostartOn(string(text))
}

// SetRunAtLogin writes the autostart entry for `program`, or removes it.
func (d *Desktop) SetRunAtLogin(program string, on bool) error {
	if !on {
		if err := os.Remove(AutostartPath()); err != nil && !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		return nil
	}
	text, err := d.Entry(program).Text(true)
	if err != nil {
		return err
	}
	return writeFile(AutostartPath(), []byte(text), 0o644)
}

// SetBringToFront does nothing: the desktop decides what comes forward
// (Linux.BringToFront).
func (d *Desktop) SetBringToFront(on bool) {}

func (d *Desktop) ListenForQuit(quit func()) (func(), error) { return ListenForQuit(quit) }

// FindSlicers looks for the slicers in the desktop's entries, Flatpak's
// and Snap's among them, and for AppImages where people keep them
// (finder).
func (d *Desktop) FindSlicers() ([]slicers.Found, []slicers.Skipped) {
	f := &finder{
		home:         home(),
		entryFolders: entryFolders(home(), dataHome(), os.Getenv("XDG_DATA_DIRS")),
		appImages:    appImageFolders(home()),
		lookPath:     exec.LookPath,
		isProgram:    files{}.IsProgram,
		exists: func(path string) bool {
			_, err := os.Stat(path)
			return err == nil
		},
		run: output,
	}
	if text, err := os.ReadFile("/etc/os-release"); err == nil {
		f.distribution = osName(string(text))
	}
	return f.find()
}

// output is what a program prints, in the C locale so it reads the same
// everywhere, given 10 seconds.
func output(name string, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.Env = append(os.Environ(), "LC_ALL=C")
	out, err := cmd.Output()
	return string(out), err
}

// ProgramName is the program file's name, without an AppImage's
// .AppImage, for Add a slicer's question of what it is called.
func (d *Desktop) ProgramName(program string) string {
	name := filepath.Base(program)
	if strings.HasSuffix(strings.ToLower(name), ".appimage") {
		name = name[:len(name)-len(".appimage")]
	}
	return name
}

// MappedHosts is nothing on Linux: the helper tries no share the server
// names by itself, and opens one only at the person's press.
func (d *Desktop) MappedHosts() []string { return nil }

// SearchLibrary looks for the library among the shares in the mount
// table (search). The share the server names is not tried here: on
// Linux a share that is not open has no folder to try, and opening it is
// the person's *Open the share*.
func (d *Desktop) SearchLibrary(ctx context.Context, serverRoot, _ string, samples [][]string) *library.Match {
	table, err := os.ReadFile("/proc/self/mountinfo")
	if err != nil {
		return nil
	}
	return search(ctx, parseMountinfo(string(table)), serverRoot, samples)
}

// CheckLibrary counts how many of the server's sample folders are under
// the folder the person picked.
func (d *Desktop) CheckLibrary(ctx context.Context, folder string, samples [][]string) library.Match {
	return checkFolder(ctx, folder, samples)
}

// Paths are Linux's path rules (paths).
func (d *Desktop) Paths() opener.Paths { return paths{} }

// writeFile writes through a temporary file in the same folder and a
// rename, so a reader never sees half of it, making the folder first.
func writeFile(path string, data []byte, mode os.FileMode) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	temp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	name := temp.Name()
	defer os.Remove(name)
	if _, err := temp.Write(data); err != nil {
		temp.Close()
		return err
	}
	if err := temp.Chmod(mode); err != nil {
		temp.Close()
		return err
	}
	if err := temp.Close(); err != nil {
		return err
	}
	return os.Rename(name, path)
}

// dialogPrograms are what the dialogs library runs on Linux, in the order
// it looks for them (github.com/ncruces/zenity).
var dialogPrograms = []string{"qarma", "zenity", "matedialog"}

// HasDialogs says whether one of them is installed. Without one, every
// dialog fails as if it were cancelled, and the helper could ask nothing.
func HasDialogs() bool {
	for _, program := range dialogPrograms {
		if _, err := exec.LookPath(program); err == nil {
			return true
		}
	}
	return false
}

// NotifyAlone shows a notification before there is a tray, for what must
// be said when the helper cannot run.
func NotifyAlone(title, text string) {
	(&notifier{appName: title, icon: IconPath(), clicks: map[uint32]func(){}}).show(title, text, nil)
}
