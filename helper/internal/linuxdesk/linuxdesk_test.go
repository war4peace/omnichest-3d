//go:build linux

package linuxdesk

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
)

// TestTheHelpersFilesFollowTheXDGFolders: the settings under the config
// folder, the program and its icon under the data folder, the entries
// where the desktop reads them - and an XDG variable that is not an
// absolute path is ignored, as the spec says.
func TestTheHelpersFilesFollowTheXDGFolders(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("XDG_CONFIG_HOME", "")
	t.Setenv("XDG_DATA_HOME", "relative/data")
	want := map[string]string{
		"DataDir":          filepath.Join(home, ".config", "omnichest3d-helper"),
		"InstalledProgram": filepath.Join(home, ".local", "share", "omnichest3d-helper", "OmniChest3D-Helper"),
		"IconPath":         filepath.Join(home, ".local", "share", "omnichest3d-helper", "omnichest3d-helper.png"),
		"MenuEntryPath":    filepath.Join(home, ".local", "share", "applications", "omnichest3d-helper.desktop"),
		"AutostartPath":    filepath.Join(home, ".config", "autostart", "omnichest3d-helper.desktop"),
	}
	got := map[string]string{
		"DataDir": DataDir(), "InstalledProgram": InstalledProgram(), "IconPath": IconPath(),
		"MenuEntryPath": MenuEntryPath(), "AutostartPath": AutostartPath(),
	}
	for name, path := range want {
		if got[name] != path {
			t.Errorf("%s is %s, want %s", name, got[name], path)
		}
	}
	t.Setenv("XDG_CONFIG_HOME", "/elsewhere/config")
	if DataDir() != "/elsewhere/config/omnichest3d-helper" {
		t.Errorf("XDG_CONFIG_HOME was not used: %s", DataDir())
	}
}

// TestTheExecLineCarriesAnyProgramPath: quoted always, with the spec's
// escapes inside the quotes and again for the string, and % doubled - so
// a home folder with a space, a $, a quote or a backslash in its name
// still starts the helper, and nothing in it is read as anything else.
func TestTheExecLineCarriesAnyProgramPath(t *testing.T) {
	cases := map[string]string{
		"/home/workbench/.local/share/omnichest3d-helper/OmniChest3D-Helper": `"/home/workbench/.local/share/omnichest3d-helper/OmniChest3D-Helper"`,
		"/home/Jo Smith/OmniChest3D-Helper":                                  `"/home/Jo Smith/OmniChest3D-Helper"`,
		"/home/a$b/x":                                                        `"/home/a\\$b/x"`,
		`/home/say"hi"/x`:                                                    `"/home/say\\"hi\\"/x"`,
		"/home/back\\slash/x":                                                `"/home/back\\\\slash/x"`,
		"/home/100%/x":                                                       `"/home/100%%/x"`,
		"/home/tick`/x":                                                      "\"/home/tick\\\\`/x\"",
	}
	for program, want := range cases {
		got, err := execField(program)
		if err != nil || got != want {
			t.Errorf("%q: got %s (%v), want %s", program, got, err, want)
		}
	}
	for _, program := range []string{"/home/a\nb/x", "/home/a\x00b"} {
		if _, err := execField(program); err == nil {
			t.Errorf("%q was written into an entry", program)
		}
	}
}

func TestTheEntriesSayWhatTheDesktopReads(t *testing.T) {
	e := Entry{Name: "OmniChest 3D helper", Comment: `Opens models\n`, Program: "/p/OmniChest3D-Helper", Icon: "/p/i.png"}
	menu, err := e.Text(false)
	if err != nil {
		t.Fatal(err)
	}
	for _, line := range []string{"[Desktop Entry]", "Type=Application", "Name=OmniChest 3D helper",
		`Comment=Opens models\\n`, `Exec="/p/OmniChest3D-Helper"`, "Icon=/p/i.png", "Terminal=false"} {
		if !strings.Contains(menu, line+"\n") {
			t.Errorf("the menu entry has no line %q:\n%s", line, menu)
		}
	}
	if strings.Contains(menu, "Autostart") {
		t.Errorf("the menu entry says it starts at login:\n%s", menu)
	}
	autostart, _ := e.Text(true)
	if !strings.Contains(autostart, "X-GNOME-Autostart-enabled=true\n") || !autostartOn(autostart) {
		t.Errorf("the autostart entry is not switched on:\n%s", autostart)
	}
}

// TestADesktopsOwnSwitchIsHonoured: GNOME's and Plasma's startup settings
// switch an entry off inside it, and the tick says so rather than undoing
// it.
func TestADesktopsOwnSwitchIsHonoured(t *testing.T) {
	on := "[Desktop Entry]\nType=Application\nExec=x\n"
	if !autostartOn(on) {
		t.Error("an entry with nothing switched off reads as off")
	}
	for _, off := range []string{"Hidden=true", "X-GNOME-Autostart-enabled=false", " Hidden = true "} {
		if autostartOn(on + off + "\n") {
			t.Errorf("%q still reads as on", off)
		}
	}
	if !autostartOn(on + "[Desktop Action other]\nHidden=true\n") {
		t.Error("another group's Hidden switched the entry off")
	}
}

// TestRunsAtLoginReadsTheAutostartEntry: written for the program, read
// back as on, removed and read back as off, and removing it twice is no
// fault.
func TestRunsAtLoginReadsTheAutostartEntry(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("XDG_CONFIG_HOME", "")
	d := &Desktop{title: "OmniChest 3D helper"}
	if d.RunsAtLogin() {
		t.Fatal("on before anything was written")
	}
	if err := d.SetRunAtLogin("/p/OmniChest3D-Helper", true); err != nil {
		t.Fatal(err)
	}
	text, _ := os.ReadFile(AutostartPath())
	if !d.RunsAtLogin() || !strings.Contains(string(text), `Exec="/p/OmniChest3D-Helper"`) {
		t.Errorf("not on, or not for the program:\n%s", text)
	}
	for range 2 {
		if err := d.SetRunAtLogin("", false); err != nil {
			t.Fatal(err)
		}
	}
	if d.RunsAtLogin() {
		t.Error("still on after it was turned off")
	}
}

// TestMenuLabelsKeepTheirUnderscores: the desktop's menu reads an
// underscore as an access key and hides it, so "stl_lib" came out
// "stllib".
func TestMenuLabelsKeepTheirUnderscores(t *testing.T) {
	if got := menuLabel("Library folder for stl_lib: /mnt/a_b…"); got != "Library folder for stl__lib: /mnt/a__b…" {
		t.Error(got)
	}
	if got := menuLabel("a\tb\x00c"); got != "a b c" {
		t.Errorf("%q", got)
	}
}

// TestAMenuOfTheSameShapeIsUpdatedInPlace: words and greys do not change
// the shape, and a tick, a separator or a submenu does.
func TestAMenuOfTheSameShapeIsUpdatedInPlace(t *testing.T) {
	base := []desktop.MenuItem{
		{Label: "V-Core 3 500 · 43%"},
		{Separator: true},
		{Label: "Slicers", Children: []desktop.MenuItem{{Label: "PrusaSlicer", Checked: true}}},
		{Label: "Start at login"},
	}
	same := []desktop.MenuItem{
		{Label: "V-Core 3 500 · 44%", Disabled: true},
		{Separator: true},
		{Label: "Slicers", Children: []desktop.MenuItem{{Label: "PrusaSlicer 2.9.7", Checked: true}}},
		{Label: "Start at login"},
	}
	if shape(base) != shape(same) {
		t.Errorf("words changed the shape: %s and %s", shape(base), shape(same))
	}
	ticked := append([]desktop.MenuItem{}, base...)
	ticked[3] = desktop.MenuItem{Label: "Start at login", Checked: true}
	if shape(base) == shape(ticked) {
		t.Error("a tick did not change the shape, so it would not be drawn")
	}
	if shape(base) == shape(base[1:]) {
		t.Error("a line fewer is the same shape")
	}
}

func TestASampleIsLookedForOnlyUnderTheFolder(t *testing.T) {
	if path, ok := under("/mnt/models", []string{"Anime", "Dragon Ball"}); !ok || path != "/mnt/models/Anime/Dragon Ball" {
		t.Error(path, ok)
	}
	for _, sample := range [][]string{{".."}, {"a", "../b"}, {""}, {"."}, {"a/b"}, {"a\x00"}} {
		if path, ok := under("/mnt/models", sample); ok {
			t.Errorf("%q leads to %s", sample, path)
		}
	}
}

// TestTheLibraryCheckCountsTheSamplesThere is the folder picked by hand,
// until the mount table is read.
func TestTheLibraryCheckCountsTheSamplesThere(t *testing.T) {
	root := t.TempDir()
	for _, dir := range []string{"Anime/Dragon Ball", "Cosplay"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	match := (&Desktop{}).CheckLibrary(context.Background(), root+"/", [][]string{{"Anime", "Dragon Ball"}, {"Cosplay"}, {"Gone"}, {".."}})
	if match.Path != root || match.Found != 2 || match.Of != 4 {
		t.Errorf("%+v", match)
	}
}

func TestOnlyWebPagesAreOpened(t *testing.T) {
	for _, address := range []string{"http://server.home:9791/computers", "https://example.com/"} {
		if !openableURL(address) {
			t.Errorf("%s was refused", address)
		}
	}
	for _, address := range []string{"file:///etc/passwd", "javascript:alert(1)", "/home/x", "http://", "--help"} {
		if openableURL(address) {
			t.Errorf("%s would be handed to xdg-open", address)
		}
	}
}

func TestANotificationShowsMarkupAsText(t *testing.T) {
	if got := escapeMarkup("Opening <v2> Tools & Toys.stl"); got != "Opening &lt;v2&gt; Tools &amp; Toys.stl" {
		t.Error(got)
	}
}

// TestTheKeyIsAFileOnlyThisUserReads: unsealed, in a folder of mode 700
// and a file of mode 600.
func TestTheKeyIsAFileOnlyThisUserReads(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "omnichest3d-helper")
	store, err := config.Open(dir, Secrets{})
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SetKey("key-1"); err != nil {
		t.Fatal(err)
	}
	if store.Key() != "key-1" {
		t.Errorf("read back %q", store.Key())
	}
	folder, _ := os.Stat(dir)
	key, err := os.Stat(filepath.Join(dir, "key.bin"))
	if err != nil {
		t.Fatal(err)
	}
	if folder.Mode().Perm() != 0o700 || key.Mode().Perm() != 0o600 {
		t.Errorf("folder %v, key %v", folder.Mode().Perm(), key.Mode().Perm())
	}
}

// TestLinuxSaysWhatItOffers: no "Bring opened windows to the front",
// which the desktop decides, and "Remove from this computer…", since
// there is no list of installed programs to remove the helper from.
func TestLinuxSaysWhatItOffers(t *testing.T) {
	if Linux.Name != "linux" || Linux.BringToFront || !Linux.RemoveInMenu || Linux.StartAtLogin != "Start at login" {
		t.Errorf("%+v", Linux)
	}
}

// TestOnlyGnomeListsThePrintersInline: XDG_CURRENT_DESKTOP is a list,
// and Ubuntu's begins with its own name.
func TestOnlyGnomeListsThePrintersInline(t *testing.T) {
	for desktops, inline := range map[string]bool{
		"ubuntu:GNOME": true, "GNOME": true, "GNOME-Classic:GNOME": true, "gnome": true,
		"KDE": false, "X-Cinnamon": false, "XFCE": false, "": false,
	} {
		platform := platformOn(desktops)
		if platform.PrintersInline != inline {
			t.Errorf("%q: inline is %v", desktops, platform.PrintersInline)
		}
		if !platform.ChoicesInline || platform.Name != Linux.Name {
			t.Errorf("%q changes more than the printers: %+v", desktops, platform)
		}
	}
	if Linux.PrintersInline {
		t.Error("one desktop's answer was kept for every other")
	}
}
