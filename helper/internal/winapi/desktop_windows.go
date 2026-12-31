//go:build windows

package winapi

import (
	"context"
	"errors"
	"slices"
	"strings"

	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/dialogs"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/share"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

// Desktop is this Windows machine as the program logic sees it
// (desktop.Desktop): System for the files, the programs and the shell,
// Tray for the notification area, and the package's own functions for
// the rest. Nothing here decides anything; each method is the call the
// helper made before the program logic was split from Windows.
type Desktop struct {
	System
	tray    windowsTray
	dialogs dialogs.Zenity
}

var _ desktop.Desktop = (*Desktop)(nil)

// NewDesktop is Windows, with `title` - the helper's name - in every
// dialog's title bar.
func NewDesktop(title string) *Desktop {
	return &Desktop{
		tray:    windowsTray{NewTray()},
		dialogs: dialogs.Zenity{Title: title, Programs: programPatterns},
	}
}

func (d *Desktop) Tray() desktop.Tray           { return d.tray }
func (d *Desktop) Dialogs() desktop.Dialogs     { return d.dialogs }
func (d *Desktop) Platform() desktop.Platform   { return Windows }
func (d *Desktop) Paths() opener.Paths          { return winpath.Rules{} }
func (d *Desktop) OpenURL(address string) error { return OpenURL(address) }

func (d *Desktop) RunsAtLogin() bool {
	_, on := RunsAtLogin()
	return on
}

func (d *Desktop) SetRunAtLogin(program string, on bool) error { return SetRunAtLogin(program, on) }
func (d *Desktop) SetBringToFront(on bool)                     { SetBringToFront(on) }

func (d *Desktop) ListenForQuit(quit func()) (func(), error) { return ListenForQuit(quit) }

// FindSlicers reads the registry, App Paths and the Store's packages.
func (d *Desktop) FindSlicers() ([]slicers.Found, []slicers.Skipped) {
	return slicers.Detect(d.System)
}

// ProgramName is the program's own product name, or its file name
// without .exe.
func (d *Desktop) ProgramName(program string) string {
	if name := d.ProductName(program); name != "" {
		return name
	}
	return strings.TrimSuffix(winpath.Base(program), ".exe")
}

// SearchLibrary tries each mapped drive and the share behind it, then
// `address`, the share the server says the library is on, \\tower\Software,
// which Windows opens with the person's own sign-in, as Explorer does when
// the address is typed in. The helper hands it one only when the share's
// host is the server's own or a mapped drive's, or when the person said to
// look there. Nothing is mapped.
func (d *Desktop) SearchLibrary(ctx context.Context, serverRoot, address string, samples [][]string) *library.Match {
	var shares []string
	if a, ok := share.Parse(address); ok {
		shares = append(shares, a.UNC())
	}
	return library.Search(ctx, d.System, serverRoot, samples, shares...)
}

// MappedHosts are the servers the network drives are mapped to, each
// once: tower for V: on \\tower\Software.
func (d *Desktop) MappedHosts() []string {
	var hosts []string
	for _, drive := range d.Drives() {
		host, _, _, ok := winpath.SplitUNC(drive.UNC)
		if ok && !slices.ContainsFunc(hosts, func(h string) bool { return strings.EqualFold(h, host) }) {
			hosts = append(hosts, host)
		}
	}
	return hosts
}

// ShareOf is nothing on Windows: a library's folder is a mapped drive or
// a share's own path, which Windows reaches itself.
func (d *Desktop) ShareOf(string) (string, string) { return "", "" }

// OpenShare is not offered on Windows (Platform.OpensShares).
func (d *Desktop) OpenShare(context.Context, string) (string, error) {
	return "", errors.New("the helper does not open shares on Windows")
}

// StartUpdate is not offered on Windows (Platform.UpdatesItself): its
// update is downloaded from the Computers page.
func (d *Desktop) StartUpdate(string) error {
	return errors.New("the helper does not install its own update on Windows")
}

// CheckLibrary also finds the \\server\share form of a folder on a
// mapped drive, which is kept beside it.
func (d *Desktop) CheckLibrary(ctx context.Context, folder string, samples [][]string) library.Match {
	match := library.Check(ctx, d.System, folder, samples)
	match.UNC = library.UNCFor(match.Path, d.Drives())
	return match
}

// windowsTray is Tray, as desktop.Tray: Run takes the menu and the click
// that Tray keeps in its fields.
type windowsTray struct{ *Tray }

func (t windowsTray) Run(title string, menu func() []MenuItem, clicked func()) error {
	t.Menu, t.OnBalloonClick = menu, clicked
	return t.Tray.Run(title)
}
