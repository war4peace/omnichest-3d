package app

import (
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winapi"
)

// `internal/app` was 1,001 lines of Windows-only code with no tests.
// What the menu says is not a Windows question.

func labels(items []desktop.MenuItem) []string {
	var out []string
	for _, item := range items {
		if item.Separator {
			out = append(out, "---")
			continue
		}
		out = append(out, item.Label)
	}
	return out
}

func find(t *testing.T, items []desktop.MenuItem, prefix string) desktop.MenuItem {
	t.Helper()
	for _, item := range items {
		if strings.HasPrefix(item.Label, prefix) {
			return item
		}
	}
	t.Fatalf("no menu item starting %q in %v", prefix, labels(items))
	return desktop.MenuItem{}
}

func TestAPairingCodeIsShownWithTheWayOutOfIt(t *testing.T) {
	items := buildMenu(menuState{PairingCode: "QRST-UVWX"}, menuActions{})

	got := labels(items)
	if got[0] != "Type this code on the Computers page: QRST-UVWX" {
		t.Fatalf("%v", got)
	}
	// The code is in the menu precisely so hiding the box does not lose
	// it, and "Stop pairing" is the only thing that ends the wait.
	if find(t, items, "Stop pairing").Label == "" || find(t, items, "Open the Computers page").Label == "" {
		t.Error(got)
	}
	for _, label := range got {
		if strings.HasPrefix(label, "Pair") {
			t.Errorf("pairing is already in progress: %v", got)
		}
	}
}

func TestPairingSaysWhetherThisComputerIsPairedAlready(t *testing.T) {
	if l := find(t, buildMenu(menuState{Paired: true}, menuActions{}), "Pair").Label; l != "Pair again…" {
		t.Error(l)
	}
	if l := find(t, buildMenu(menuState{}, menuActions{}), "Pair").Label; l != "Pair with OmniChest 3D…" {
		t.Error(l)
	}
}

func TestUpdateAvailableOnlyWhenThereIsOne(t *testing.T) {
	// The caller passes "" when the shipped version equals the running
	// one; a line that is always there says nothing.
	for _, label := range labels(buildMenu(menuState{Version: "0.0.1+abc"}, menuActions{})) {
		if strings.HasPrefix(label, "Update available") {
			t.Fatal("offered an update to a helper that is up to date")
		}
	}
	items := buildMenu(menuState{Version: "0.0.1+abc", Update: "0.0.2+def"}, menuActions{})
	if find(t, items, "Update available").Label != "Update available (0.0.2+def)" {
		t.Fatalf("%v", labels(items))
	}
	// And it sits directly under the running version, so the two read
	// together.
	got := labels(items)
	for i, label := range got {
		if strings.HasPrefix(label, "Update available") && got[i-1] != "0.0.1+abc" {
			t.Errorf("the version above it is %q", got[i-1])
		}
	}
}

func TestAPrinterThatIsOffIsGreyedAndOpensNothing(t *testing.T) {
	online := protocol.Printer{ID: 1, Name: "VCore 3", Summary: "Idle", Online: true, WebURL: "http://192.0.2.74/"}
	off := protocol.Printer{ID: 2, Name: "V-Minion", Summary: "Offline", WebURL: "http://192.0.2.76/"}
	opened := ""

	items := buildMenu(
		menuState{Printers: protocol.Printers{Printers: []protocol.Printer{online, off}}},
		menuActions{OpenPrinter: func(page, name string) { opened = name + " " + page }},
	)

	first, second := items[0], items[1]
	if first.Label != "VCore 3: Idle" || first.Disabled {
		t.Fatalf("%+v", first)
	}
	if second.Label != "V-Minion: Offline" || !second.Disabled {
		t.Fatalf("%+v", second)
	}
	if second.Do != nil {
		t.Error("a printer that is off must not offer its page - it would not load")
	}
	first.Do()
	if opened != "VCore 3 http://192.0.2.74/" {
		t.Errorf("%q", opened)
	}
	// The printers lead the menu, and a separator follows them.
	if items[2].Separator != true {
		t.Errorf("%v", labels(items))
	}
}

func TestAPrinterWhoseAddressCarriesAPathOpensNothing(t *testing.T) {
	// The rule that sits next to an emergency stop: a plain GET to a
	// path such as /printer/emergency_stop stops the printer, so
	// printers.WebPage refuses anything but a bare root, and the menu
	// then offers no click at all.
	items := buildMenu(menuState{Printers: protocol.Printers{Printers: []protocol.Printer{{
		ID: 1, Name: "VCore 3", Summary: "Idle", Online: true,
		WebURL: "http://192.0.2.74/printer/emergency_stop",
	}}}}, menuActions{OpenPrinter: func(string, string) { t.Fatal("that must never be openable") }})

	if items[0].Do != nil {
		t.Fatal("an address with a path on it was offered as a link")
	}
}

func TestTheLibraryLineSaysWhenNoFolderIsSet(t *testing.T) {
	if l := find(t, buildMenu(menuState{}, menuActions{}), "Library folder").Label; l != "Library folder: not set…" {
		t.Error(l)
	}
	items := buildMenu(menuState{Libraries: []libraryLine{{Root: "/mnt/nas/stl_lib", Label: "stl_lib", Path: `V:\3DPrinting\Models`}}}, menuActions{})
	if l := find(t, items, "Library folder").Label; l != `Library folder: V:\3DPrinting\Models…` {
		t.Error(l)
	}
}

// One line per server library, each naming its library and opening the
// chooser for that one.
func TestThereIsALibraryLinePerServerLibrary(t *testing.T) {
	var chosen []string
	items := buildMenu(menuState{Libraries: []libraryLine{
		{Root: "/mnt/nas/stl_lib", Label: "stl_lib", Path: `\\tower\stl_lib`},
		{Root: "/mnt/models", Label: "Models"},
	}}, menuActions{ChooseLibrary: func(root string) { chosen = append(chosen, root) }})

	dev := find(t, items, "Library folder for stl_lib")
	models := find(t, items, "Library folder for Models")
	if dev.Label != `Library folder for stl_lib: \\tower\stl_lib…` || models.Label != "Library folder for Models: not set…" {
		t.Error(dev.Label, models.Label)
	}
	models.Do()
	dev.Do()
	if strings.Join(chosen, "|") != "/mnt/models|/mnt/nas/stl_lib" {
		t.Error(chosen)
	}
	if got := labels(items); strings.Index(strings.Join(got, "\n"), "Library folder for Models") >
		strings.Index(strings.Join(got, "\n"), "Slicers") {
		t.Error("the library lines come before Slicers", got)
	}
}

// A line of its own after the libraries', and none where the server names
// no download folder.
func TestTheDownloadFolderHasALineAfterTheLibraries(t *testing.T) {
	var chosen string
	state := menuState{
		Libraries: []libraryLine{{Root: "/mnt/a", Label: "a"}, {Root: "/mnt/b", Label: "b"}},
		Downloads: &libraryLine{Root: "/mnt/nas/stl_dl"},
	}
	items := buildMenu(state, menuActions{ChooseLibrary: func(root string) { chosen = root }})
	lines := labels(items)
	after := slices.Index(lines, "Library folder for b: not set…") + 1
	if lines[after] != "Download folder: not set…" {
		t.Fatalf("%q", lines)
	}
	if items[after].Do(); chosen != "/mnt/nas/stl_dl" {
		t.Errorf("it chooses the folder for %q", chosen)
	}
	state.Downloads = nil
	for _, label := range labels(buildMenu(state, menuActions{})) {
		if strings.HasPrefix(label, "Download folder") {
			t.Errorf("offered: %q", label)
		}
	}
}

func TestTheLibraryLinesComeFromTheServerOrFromTheFoldersKept(t *testing.T) {
	var cfg config.Config
	cfg.SetLibrary(config.Library{ServerRoot: "/mnt/nas/stl_lib", Path: `V:\stl_lib`})
	server := []protocol.ServerLibrary{{Root: "/mnt/nas/stl_lib", Label: "stl_lib"}, {Root: "/mnt/models", Label: "Models"}}

	lines := libraryLines(server, cfg)
	if len(lines) != 2 || lines[0].Path != `V:\stl_lib` || lines[1].Path != "" || lines[1].Label != "Models" {
		t.Errorf("%+v", lines)
	}
	// Before the server has said: the folders this computer keeps, a kept
	// one without a label named by its last folder.
	offline := libraryLines(nil, cfg)
	if len(offline) != 1 || offline[0].Label != "stl_lib" || offline[0].Path != `V:\stl_lib` {
		t.Errorf("%+v", offline)
	}
}

func TestTheSlicerSubmenuSaysWhatIsInstalledAndWhatIsUntested(t *testing.T) {
	list := []slicers.Slicer{
		{ID: "prusaslicer", Name: "PrusaSlicer", Version: "2.9.6", Enabled: true},
		{ID: "qidi", Name: "QIDI Studio", Version: "1.0", Enabled: false},
		{ID: "custom-mine", Name: "Mine", Version: "", Enabled: true, Custom: true},
	}
	var toggled, removed string

	// Ticked on the Computers page: PrusaSlicer alone.
	tested := map[string]bool{"prusaslicer": true}

	items := slicerItems(list, tested, slicerActions{
		Toggle: func(id string, enabled bool) { toggled = id },
		Remove: func(id string) { removed = id },
	}, false)

	got := labels(items)
	if !strings.HasPrefix(got[0], "PrusaSlicer") || strings.Contains(got[0], "not yet tested") {
		t.Errorf("%v", got)
	}
	if !strings.Contains(got[1], "not yet tested") {
		t.Errorf("a recipe nobody has run should say so: %v", got)
	}
	if strings.Contains(got[2], "not yet tested") {
		t.Errorf("a slicer the user added by hand is not one of our untested recipes: %v", got)
	}
	if !items[0].Checked || items[1].Checked {
		t.Errorf("the tick is whether it is offered: %+v", items[:2])
	}
	items[1].Do()
	if toggled != "qidi" {
		t.Errorf("%q", toggled)
	}
	// A custom slicer can be taken away again; a recipe cannot.
	find(t, items[2].Children, "Remove").Do()
	if removed != "custom-mine" {
		t.Errorf("%q", removed)
	}
	if last := got[len(got)-2:]; last[0] != "Rescan" || last[1] != "Add a slicer…" {
		t.Errorf("%v", got)
	}
}

// Until a wait has said which slicers are ticked - a server from before
// the ticks says nothing of them - no slicer is called untested: the
// tray cannot know, and the list it used to carry is gone.
func TestNoSlicerIsCalledUntestedUntilTheServerHasSaid(t *testing.T) {
	list := []slicers.Slicer{{ID: "bambustudio", Name: "Bambu Studio", Version: "2.3", Enabled: true}}

	if got := labels(slicerItems(list, nil, slicerActions{}, false)); strings.Contains(got[0], "not yet tested") {
		t.Errorf("%v", got)
	}
	if got := labels(slicerItems(list, map[string]bool{}, slicerActions{}, false)); !strings.Contains(got[0], "not yet tested") {
		t.Errorf("none ticked, so it is untested: %v", got)
	}
	if got := labels(slicerItems(list, map[string]bool{"bambustudio": true}, slicerActions{}, false)); strings.Contains(got[0], "not yet tested") {
		t.Errorf("ticked on the Computers page: %v", got)
	}
}

func TestNoSlicerFoundSaysSoRatherThanShowingNothing(t *testing.T) {
	got := labels(slicerItems(nil, nil, slicerActions{}, false))
	if got[0] != "None found" {
		t.Fatalf("%v", got)
	}
}

func TestASlicerWithTwoInstallsOffersBoth(t *testing.T) {
	list := []slicers.Slicer{{
		ID: "lychee", Name: "Lychee Slicer", Version: "7.6.6", Enabled: true,
		Program: `C:\Program Files\LycheeSlicer 7.6.6\LycheeSlicer.exe`,
		Alternatives: []slicers.Found{
			{Version: "7.6.6", Program: `C:\Program Files\LycheeSlicer 7.6.6\LycheeSlicer.exe`},
			{Version: "6.0.2", Program: `C:\Program Files\LycheeSlicer 6.0.2\LycheeSlicer.exe`},
		},
	}}
	chosen := ""

	items := slicerItems(list, map[string]bool{"lychee": true}, slicerActions{Choose: func(id, program string) { chosen = program }}, false)

	children := items[0].Children
	if items[0].Do != nil {
		t.Error("an item with a submenu must not also be clickable - Windows ignores the click")
	}
	// The slicer itself is the first line of its own submenu, so it can
	// still be switched off.
	if !strings.HasPrefix(children[0].Label, "Lychee Slicer") || !children[1].Separator {
		t.Fatalf("%v", labels(children))
	}
	if !find(t, children, "Use 7.6.6").Checked || find(t, children, "Use 6.0.2").Checked {
		t.Error("the tick is on the one in use")
	}
	find(t, children, "Use 6.0.2").Do()
	if !strings.Contains(chosen, "6.0.2") {
		t.Errorf("%q", chosen)
	}
}

func TestALinuxSlicersChoicesAreLinesUnderIt(t *testing.T) {
	// Two installs of one slicer on a Linux desktop may share a version,
	// and are named by form; and GNOME draws a menu three deep as a strip
	// one line tall, so the other install, and Remove for a slicer added
	// by hand, are lines under the slicer's own
	// (desktop.Platform.ChoicesInline).
	list := slicers.Active([]slicers.Found{
		{RecipeID: "prusaslicer", Version: "2.9.7", Form: "Flathub", Program: "/var/lib/flatpak/exports/bin/com.prusa3d.PrusaSlicer"},
		{RecipeID: "prusaslicer", Version: "2.9.6", Form: "Ubuntu package", Program: "/usr/bin/prusa-slicer"},
		{RecipeID: "cura", Version: "5.14.0", Form: "AppImage", Program: "/home/u/Applications/Cura.AppImage"},
	}, slicers.Settings{Custom: []slicers.Custom{{ID: "custom-chitubox", Name: "CHITUBOX", Program: "/opt/chitubox/CHITUBOX"}}})
	var toggled, chosen, removed string

	items := slicerItems(list, map[string]bool{"prusaslicer": true, "cura": true}, slicerActions{
		Toggle: func(id string, enabled bool) { toggled = id },
		Choose: func(id, program string) { chosen = id + " " + program },
		Remove: func(id string) { removed = id },
	}, true)

	want := []string{
		"PrusaSlicer 2.9.7, Flathub",
		choiceIndent + "Use 2.9.6, Ubuntu package",
		// Shown with its slicer, whose installation it is, and tested apart.
		"PrusaSlicer G-code Viewer 2.9.7, Flathub (not yet tested)",
		"UltiMaker Cura 5.14.0, AppImage",
		"CHITUBOX",
		choiceIndent + "Remove",
	}
	if got := labels(items); len(got) < len(want) || !slices.Equal(got[:len(want)], want) {
		t.Fatalf("%q", got)
	}
	for _, item := range items {
		if len(item.Children) > 0 {
			t.Errorf("%q has a menu of its own", item.Label)
		}
	}
	items[0].Do()
	items[1].Do()
	items[5].Do()
	if toggled != "prusaslicer" || chosen != "prusaslicer /usr/bin/prusa-slicer" || removed != "custom-chitubox" {
		t.Errorf("toggled %q, chose %q, removed %q", toggled, chosen, removed)
	}
	// Windows keeps its own menu for them, the one in use ticked.
	children := slicerItems(list, nil, slicerActions{}, false)[0].Children
	if !find(t, children, "Use 2.9.7, Flathub").Checked || find(t, children, "Use 2.9.6, Ubuntu package").Checked {
		t.Errorf("%v", labels(children))
	}
}

func TestWhatAConnectedWaitMeans(t *testing.T) {
	dev := protocol.ServerLibrary{Root: "/mnt/nas/stl_lib", Label: "stl_lib"}
	models := protocol.ServerLibrary{Root: "/mnt/models", Label: "Models"}
	other := protocol.ServerLibrary{Root: "/mnt/nas/stl_out", Label: "stl_out"}
	// stl_lib at a new root: a repoint keeps the library's name.
	moved := protocol.ServerLibrary{Root: "/mnt/nas/stl_lib_new", Label: "stl_lib"}
	devFolder := config.Library{ServerRoot: dev.Root, Label: dev.Label, Path: `V:\stl_lib`}
	modelsFolder := config.Library{ServerRoot: models.Root, Label: models.Label, Path: `V:\Models`}
	cases := []struct {
		name      string
		account   string
		mapped    []config.Library
		seen      []string
		server    []protocol.ServerLibrary
		wantIcon  desktop.Icon
		wantLine  string
		wantAdded int
	}{
		{
			name: "paired, with a folder", account: "workbench", mapped: []config.Library{devFolder},
			server:   []protocol.ServerLibrary{dev},
			wantIcon: desktop.IconNormal, wantLine: "Connected as workbench",
		},
		{
			name: "no folder chosen yet", account: "workbench", server: []protocol.ServerLibrary{dev},
			wantIcon: desktop.IconAttention, wantLine: "Connected as workbench, no library folder set",
		},
		{
			name: "no account name known", mapped: []config.Library{{ServerRoot: "/a", Path: `C:\a`}},
			server:   []protocol.ServerLibrary{{Root: "/a"}},
			wantIcon: desktop.IconNormal, wantLine: "Connected",
		},
		{
			name: "the server's library moved", account: "workbench", mapped: []config.Library{devFolder},
			server:   []protocol.ServerLibrary{moved},
			wantIcon: desktop.IconAttention, wantLine: "The server moved the library stl_lib", wantAdded: 1,
		},
		{
			// Still moved, and already said: the icon stays, the balloon
			// does not come again.
			name: "the move already said", account: "workbench", mapped: []config.Library{devFolder},
			seen: []string{moved.Root}, server: []protocol.ServerLibrary{moved},
			wantIcon: desktop.IconAttention, wantLine: "The server moved the library stl_lib",
		},
		{
			name: "a move beside a library with a folder", account: "workbench",
			mapped: []config.Library{devFolder, modelsFolder}, seen: []string{dev.Root, models.Root},
			server:   []protocol.ServerLibrary{moved, models},
			wantIcon: desktop.IconAttention, wantLine: "The server moved the library stl_lib", wantAdded: 1,
		},
		{
			// The one library went and another, under another name, came:
			// that is a library added, then one with no folder.
			name: "another library in place of the one", account: "workbench", mapped: []config.Library{devFolder},
			server:   []protocol.ServerLibrary{other},
			wantIcon: desktop.IconAttention, wantLine: "The server added the library stl_out", wantAdded: 1,
		},
		{
			name: "another library, already said", account: "workbench", mapped: []config.Library{devFolder},
			seen: []string{other.Root}, server: []protocol.ServerLibrary{other},
			wantIcon: desktop.IconAttention, wantLine: "Connected as workbench, no folder for stl_out",
		},
		{
			// A server that says nothing about its libraries says nothing:
			// silence is not a change.
			name: "the answer names no library", account: "workbench", mapped: []config.Library{devFolder},
			wantIcon: desktop.IconNormal, wantLine: "Connected as workbench",
		},
		{
			name: "the server added a library", account: "workbench", mapped: []config.Library{devFolder},
			seen: []string{dev.Root}, server: []protocol.ServerLibrary{dev, models},
			wantIcon: desktop.IconAttention, wantLine: "The server added the library Models", wantAdded: 1,
		},
		{
			// Said once: a computer need not have a folder for every
			// library, so the icon goes back, and the line says which.
			name: "a library added and already said", account: "workbench", mapped: []config.Library{devFolder},
			seen: []string{dev.Root, models.Root}, server: []protocol.ServerLibrary{dev, models},
			wantIcon: desktop.IconNormal, wantLine: "Connected as workbench, no folder for Models",
		},
		{
			name: "a folder for each", account: "workbench", mapped: []config.Library{modelsFolder, devFolder},
			server:   []protocol.ServerLibrary{dev, models},
			wantIcon: desktop.IconNormal, wantLine: "Connected as workbench",
		},
		{
			// A folder from a helper before the list kept no name: it is
			// never taken for a library that moved.
			name: "a folder kept without a name", account: "workbench",
			mapped: []config.Library{{ServerRoot: dev.Root, Path: `V:\stl_lib`}},
			seen:   []string{moved.Root}, server: []protocol.ServerLibrary{moved},
			wantIcon: desktop.IconAttention, wantLine: "Connected as workbench, no folder for stl_lib",
		},
	}
	for _, c := range cases {
		got := connectedTo(c.account, c.mapped, c.server, c.seen)
		if got.Icon != c.wantIcon || got.Line != c.wantLine || len(got.Added) != c.wantAdded {
			t.Errorf("%s: %+v", c.name, got)
		}
		if (got.Notice != "") != (c.wantAdded > 0) {
			t.Errorf("%s: a balloon only for what is new: %q", c.name, got.Notice)
		}
	}
	two := connectedTo("workbench", []config.Library{devFolder}, []protocol.ServerLibrary{dev, models, other}, nil)
	if two.Line != "The server added 2 libraries (Models, stl_out)" ||
		two.Notice != "The server has 2 libraries (Models, stl_out) this computer has no folder for. "+
			"Choose their folders from the helper's menu." {
		t.Errorf("%+v", two)
	}
	again := connectedTo("workbench", []config.Library{devFolder}, []protocol.ServerLibrary{moved}, nil)
	if again.Notice != "The server moved the library stl_lib. Choose its folder again from the helper's menu." {
		t.Errorf("%q", again.Notice)
	}
}

// The state after a folder was found - a folder for stl_lib, none for
// Models, and Models already said - once stl_lib is set aside on Admin
// -> Settings and the server lists Models alone. It must not read as a
// move, "The server's library changed".
func TestConnectedToNamesTheLibraryLeftWhenTheMappedOneIsSetAside(t *testing.T) {
	models := protocol.ServerLibrary{Root: "/mnt/nas/shared/3DPrinting/Models", Label: "Models"}
	dev := config.Library{ServerRoot: "/mnt/nas/stl_lib", Label: "stl_lib", Path: `V:\stl_lib`}

	before := connectedTo("Ana", []config.Library{dev},
		[]protocol.ServerLibrary{{Root: dev.ServerRoot, Label: "stl_lib"}, models}, []string{dev.ServerRoot, models.Root})
	after := connectedTo("Ana", []config.Library{dev}, []protocol.ServerLibrary{models}, []string{dev.ServerRoot, models.Root})

	if before.Icon != desktop.IconNormal || before.Line != "Connected as Ana, no folder for Models" {
		t.Errorf("before: %+v", before)
	}
	// Nothing on the list can be opened from here now, so the icon asks
	// for attention - but nothing is new, so no balloon.
	if after.Icon != desktop.IconAttention || after.Line != "Connected as Ana, no folder for Models" ||
		after.Notice != "" || len(after.Added) != 0 {
		t.Errorf("after: %+v", after)
	}
}

func TestBringingWindowsForwardIsATickBesideStartWithWindows(t *testing.T) {
	toggled := 0
	for _, on := range []bool{true, false} {
		items := buildMenu(menuState{BringsToFront: on, Platform: winapi.Windows}, menuActions{ToggleFront: func() { toggled++ }})
		item := find(t, items, "Bring opened windows to the front")
		if item.Checked != on {
			t.Errorf("ticked %v, but the setting is %v", item.Checked, on)
		}
		got := labels(items)
		for i, label := range got {
			if label == "Start with Windows" && got[i+1] != "Bring opened windows to the front" {
				t.Errorf("not beside Start with Windows: %v", got)
			}
		}
		item.Do()
	}
	if toggled != 2 {
		t.Errorf("the tick changed the setting %d times out of 2", toggled)
	}
}

// --- what the server is doing ---------------------

func share(f float64) *float64 { return &f }

var thumbnails = protocol.Task{
	Kind: "thumbnail_backfill", Words: "Drawing thumbnails in Models", Share: share(0.607),
	Line: "Drawing thumbnails in Models: 60%",
	Details: []string{
		"6,812 of 11,231 models",
		"2 hours, 10 minutes left based on the last 30 minutes of work",
	},
	Glance: "Thumbnails · Models 60%", Page: "/admin/import?library=2",
}

func TestEachTaskIsALineBelowThePrintersWithItsDetailsAndItsPage(t *testing.T) {
	var opened []string
	now := protocol.Activity{
		Tasks:  []protocol.Task{thumbnails},
		Paused: []protocol.PausedTask{{Kind: "library_import", Words: "Importing stl_lib is paused"}},
	}
	items := buildMenu(
		menuState{Printers: protocol.Printers{Printers: []protocol.Printer{{Name: "VCore 3 500", Online: true, Summary: "Idle"}}}, Activity: now},
		menuActions{OpenTaskPage: func(page string) { opened = append(opened, page) }},
	)
	got := labels(items)
	want := []string{
		"VCore 3 500: Idle", "---",
		"Drawing thumbnails in Models: 60%", "Importing stl_lib is paused", "---",
	}
	if strings.Join(got[:len(want)], "|") != strings.Join(want, "|") {
		t.Fatalf("%v", got)
	}
	line := items[2]
	if line.Disabled || line.Do != nil {
		t.Errorf("a task's line opens its submenu: %+v", line)
	}
	if strings.Join(labels(line.Children), "|") !=
		"6,812 of 11,231 models|2 hours, 10 minutes left based on the last 30 minutes of work|---|Open its page" {
		t.Errorf("%v", labels(line.Children))
	}
	for _, detail := range line.Children[:2] {
		if !detail.Disabled {
			t.Errorf("a detail is something to read, not to click: %+v", detail)
		}
	}
	line.Children[3].Do()
	if len(opened) != 1 || opened[0] != "/admin/import?library=2" {
		t.Errorf("opened %v", opened)
	}
	if paused := items[3]; !paused.Disabled || len(paused.Children) != 0 {
		t.Errorf("a paused task is a greyed line: %+v", paused)
	}
}

func TestWithNothingRunningTheMenuIsAsItWas(t *testing.T) {
	before := labels(buildMenu(menuState{Paired: true}, menuActions{}))
	idle := protocol.Activity{Finished: []protocol.FinishedTask{{Kind: "cover_backfill", Outcome: "finished"}}}
	if after := labels(buildMenu(menuState{Paired: true, Activity: idle}, menuActions{})); strings.Join(after, "|") !=
		strings.Join(before, "|") {
		t.Errorf("a job that finished leaves the menu: %v", after)
	}
}

// TestAFailureStaysInTheMenuWhileTheServerListsIt: its notification may
// have been held back by Windows' quiet hours.
func TestAFailureStaysInTheMenuWhileTheServerListsIt(t *testing.T) {
	failed := protocol.FinishedTask{
		Kind: "reconcile", Outcome: "failed", At: "2026-11-18T07:00:00+00:00",
		Lines: []string{"The share is gone."}, Line: "Matching the library to its folders failed", Page: "/admin/pipeline",
	}
	items := buildMenu(menuState{Activity: protocol.Activity{Finished: []protocol.FinishedTask{failed}}}, menuActions{})
	line := find(t, items, "Matching the library")
	if strings.Join(labels(line.Children), "|") != "The share is gone.|---|Open its page" {
		t.Errorf("%v", labels(line.Children))
	}
}

func TestAViewersTasksAreGreyedLinesWithNothingToOpen(t *testing.T) {
	viewer := protocol.Activity{Tasks: []protocol.Task{{
		Kind: "thumbnail_backfill", Words: "thumbnails being drawn", Share: share(0.5),
		Line: "Thumbnails being drawn: 50%", Glance: "Thumbnails being drawn: 50%",
	}}}
	line := find(t, buildMenu(menuState{Activity: viewer}, menuActions{}), "Thumbnails being drawn")
	if !line.Disabled || len(line.Children) != 0 || line.Do != nil {
		t.Errorf("%+v", line)
	}
}

func TestATaskWithoutAPageHasNoOpenItsPage(t *testing.T) {
	task := thumbnails
	task.Page = ""
	line := find(t, buildMenu(menuState{Activity: protocol.Activity{Tasks: []protocol.Task{task}}}, menuActions{}), "Drawing")
	for _, label := range labels(line.Children) {
		if label == "Open its page" || label == "---" {
			t.Errorf("%v", labels(line.Children))
		}
	}
}

func TestTheIconIsMarkedWhileATaskRunsUnlessItAsksForAttention(t *testing.T) {
	running := protocol.Activity{Tasks: []protocol.Task{thumbnails}}
	icon, tip := trayLook(desktop.IconNormal, "OmniChest 3D helper: Connected as editor", running, nil, time.Now(), "")
	if icon != desktop.IconBusy || tip != "OmniChest 3D helper: Connected as editor\nThumbnails · Models 60%" {
		t.Errorf("%v %q", icon, tip)
	}
	if icon, _ := trayLook(desktop.IconAttention, "OmniChest 3D helper: Connected, no library folder set", running, nil, time.Now(), ""); icon != desktop.IconAttention {
		t.Errorf("the mark hid the attention icon: %v", icon)
	}
	if icon, tip := trayLook(desktop.IconNormal, "OmniChest 3D helper: Connected", protocol.Activity{}, nil, time.Now(), ""); icon != desktop.IconNormal ||
		tip != "OmniChest 3D helper: Connected" {
		t.Errorf("%v %q", icon, tip)
	}
}

// TestAPrintUnderWayGetsTheBlueDotAndItsLineFirst: a paused print keeps
// its dot and has no ETA; a printer with nothing under way puts nothing
// in the tooltip.
func TestAPrintUnderWayGetsTheBlueDotAndItsLineFirst(t *testing.T) {
	bucharest := time.FixedZone("EET", 2*60*60)
	at := time.Date(2026, 11, 18, 19, 0, 0, 0, bucharest)
	prints := []protocol.Printer{
		{Name: "V-Core 3 500", Printing: true, Glance: "V-Core 3 500 · 43% · ETA {eta}", ETA: "2026-11-18T18:05:00Z"},
		{Name: "V-MiniON", Printing: true, Glance: "V-MiniON · paused at 12%"},
		{Name: "Ender", Summary: "Idle"},
	}
	head := "OmniChest 3D helper: Connected as editor"

	icon, tip := trayLook(desktop.IconNormal, head, protocol.Activity{}, prints, at, "")
	if icon != desktop.IconPrinting || tip != head+"\nV-Core 3 500 · 43% · ETA 20:05\nV-MiniON · paused at 12%" {
		t.Errorf("%v %q", icon, tip)
	}
	running := protocol.Activity{Tasks: []protocol.Task{thumbnails}}
	icon, tip = trayLook(desktop.IconNormal, head, running, prints[:1], at, "")
	if icon != desktop.IconBusyPrinting || tip != head+"\nV-Core 3 500 · 43% · ETA 20:05\nThumbnails · Models 60%" {
		t.Errorf("both marks: %v %q", icon, tip)
	}
	if icon, _ := trayLook(desktop.IconAttention, head, running, prints, at, ""); icon != desktop.IconAttention {
		t.Errorf("the marks hid the attention icon: %v", icon)
	}
	if icon, tip := trayLook(desktop.IconNormal, head, protocol.Activity{}, prints[2:], at, ""); icon != desktop.IconNormal || tip != head {
		t.Errorf("an idle printer: %v %q", icon, tip)
	}
}

// TestAWarningLeadsTheMenuAndTheTooltipWithTheYellowDot: the warning is
// the top line of the menu, above the printers, and opens its page; it
// is the tooltip's first line after the connection line; and every icon
// but the attention one gets its warned twin.
func TestAWarningLeadsTheMenuAndTheTooltipWithTheYellowDot(t *testing.T) {
	bucharest := time.FixedZone("EET", 2*60*60)
	at := time.Date(2026, 12, 4, 19, 0, 0, 0, bucharest)
	spoolman := protocol.Warning{
		Key: "spoolman", Line: "Spoolman has not answered since {since}.", Since: "2026-12-04T12:02:00Z",
		Page: "/filaments",
	}
	warned := protocol.Activity{Tasks: []protocol.Task{thumbnails}, Warnings: []protocol.Warning{spoolman}}
	var opened []string
	items := buildMenu(
		menuState{
			Printers: protocol.Printers{Printers: []protocol.Printer{{Name: "VCore 3 500", Online: true, Summary: "Idle"}}},
			Activity: warned, Clock: at,
		},
		menuActions{OpenTaskPage: func(page string) { opened = append(opened, page) }},
	)
	want := []string{
		"Spoolman has not answered since 14:02.", "---", "VCore 3 500: Idle", "---",
		"Drawing thumbnails in Models: 60%", "---",
	}
	if got := labels(items); strings.Join(got[:len(want)], "|") != strings.Join(want, "|") {
		t.Fatalf("%v", got)
	}
	if items[0].Disabled || len(items[0].Children) != 0 || items[0].Do == nil {
		t.Fatalf("the warning's line opens its page itself: %+v", items[0])
	}
	items[0].Do()
	if len(opened) != 1 || opened[0] != "/filaments" {
		t.Errorf("opened %v", opened)
	}

	head := "OmniChest 3D helper: Connected as editor"
	prints := []protocol.Printer{
		{Name: "V-Core 3 500", Printing: true, Glance: "V-Core 3 500 · 43% · ETA {eta}", ETA: "2026-12-04T18:05:00Z"},
	}
	icon, tip := trayLook(desktop.IconNormal, head, warned, prints, at, "")
	if icon != desktop.IconBusyPrintingWarning ||
		tip != head+"\nSpoolman has not answered since 14:02.\nV-Core 3 500 · 43% · ETA 20:05\n+1 more" {
		t.Errorf("%v %q", icon, tip)
	}
	alone := protocol.Activity{Warnings: warned.Warnings}
	for _, c := range []struct {
		now    protocol.Activity
		prints []protocol.Printer
		want   desktop.Icon
	}{
		{alone, nil, desktop.IconWarning},
		{warned, nil, desktop.IconBusyWarning},
		{alone, prints, desktop.IconPrintingWarning},
	} {
		if icon, _ := trayLook(desktop.IconNormal, head, c.now, c.prints, at, ""); icon != c.want {
			t.Errorf("%+v: %v, want %v", c, icon, c.want)
		}
	}
	if icon, _ := trayLook(desktop.IconAttention, head, warned, prints, at, ""); icon != desktop.IconAttention {
		t.Errorf("the yellow dot hid the attention icon: %v", icon)
	}
}

// TestAWarningAPlainUserCannotOpenIsAGreyedLine: a plain user's helper
// shows the warning too, as words when its page is an admin's.
// TestAnUpdateBringsTheYellowDotAndALineAfterTheWarnings: the dot
// beside a task's and a print's, as a warning's is; the attention icon
// still outranks it.
func TestAnUpdateBringsTheYellowDotAndALineAfterTheWarnings(t *testing.T) {
	bucharest := time.FixedZone("EET", 2*60*60)
	at := time.Date(2026, 12, 5, 16, 0, 0, 0, bucharest)
	head := "OmniChest 3D helper: Connected as editor"
	prints := []protocol.Printer{
		{Name: "V-Core 3 500", Printing: true, Glance: "V-Core 3 500 · 43% · ETA {eta}", ETA: "2026-12-05T15:05:00Z"},
	}
	warned := protocol.Activity{Warnings: []protocol.Warning{{Key: "spoolman", Line: "Spoolman is not answering."}}}

	icon, tip := trayLook(desktop.IconNormal, head, warned, prints, at, "0.1.5+a705223")
	if icon != desktop.IconPrintingWarning ||
		tip != head+"\nSpoolman is not answering.\nUpdate available (0.1.5+a705223)\n+1 more" {
		// Before the print, which gives way first to Windows' 127.
		t.Errorf("%v %q", icon, tip)
	}
	if _, tip := trayLook(desktop.IconNormal, head, protocol.Activity{}, prints, at, "0.1.5+a705223"); tip !=
		head+"\nUpdate available (0.1.5+a705223)\nV-Core 3 500 · 43% · ETA 17:05" {
		t.Errorf("%q", tip)
	}
	if icon, tip := trayLook(desktop.IconNormal, head, protocol.Activity{}, nil, at, "0.1.5+a705223"); icon != desktop.IconWarning ||
		tip != head+"\nUpdate available (0.1.5+a705223)" {
		t.Errorf("%v %q", icon, tip)
	}
	busy := protocol.Activity{Tasks: []protocol.Task{thumbnails}}
	if icon, _ := trayLook(desktop.IconNormal, head, busy, nil, at, "0.1.5+a705223"); icon != desktop.IconBusyWarning {
		t.Errorf("a task and an update: %v", icon)
	}
	if icon, _ := trayLook(desktop.IconAttention, head, protocol.Activity{}, nil, at, "0.1.5+a705223"); icon != desktop.IconAttention {
		t.Errorf("the attention icon was outranked: %v", icon)
	}
	if icon, tip := trayLook(desktop.IconNormal, head, protocol.Activity{}, nil, at, ""); icon != desktop.IconNormal || tip != head {
		t.Errorf("no update, yet %v %q", icon, tip)
	}
}

func TestAWarningAPlainUserCannotOpenIsAGreyedLine(t *testing.T) {
	now := protocol.Activity{Warnings: []protocol.Warning{{Key: "share", Line: "The backups share is gone."}}}
	items := buildMenu(menuState{Activity: now, Paired: true}, menuActions{OpenTaskPage: func(string) {}})
	if items[0].Label != "The backups share is gone." || !items[0].Disabled || items[0].Do != nil || !items[1].Separator {
		t.Errorf("%v %+v", labels(items), items[0])
	}
	before := labels(buildMenu(menuState{Paired: true}, menuActions{}))
	if after := labels(buildMenu(menuState{Paired: true, Activity: protocol.Activity{}}, menuActions{})); strings.Join(after, "|") !=
		strings.Join(before, "|") {
		t.Errorf("no warning, yet the menu changed: %v", after)
	}
}

// menuLines is each item as "label|checked|disabled", a separator as ---.
func menuLines(items []desktop.MenuItem) string {
	var out []string
	for _, item := range items {
		if item.Separator {
			out = append(out, "---")
			continue
		}
		out = append(out, fmt.Sprintf("%s|%v|%v", item.Label, item.Checked, item.Disabled))
	}
	return strings.Join(out, " ;; ")
}

// TestTheWindowsMenuIsAsItWas: splitting the program logic from Windows
// changes nothing a person sees there. The line below is what buildMenu
// gave for this state before the split, printed from that code, with the
// items added since: "Open the manual".
func TestTheWindowsMenuIsAsItWas(t *testing.T) {
	items := buildMenu(menuState{
		Paired:    true,
		Libraries: []libraryLine{{Root: "/mnt/nas/stl_lib", Label: "stl_lib", Path: `V:\3DPrinting\Models`}},
		Headline:  "OmniChest 3D helper on DESK", StateLine: "Connected as workbench", Version: "0.1.1+abc",
		RunsAtLogin: true, BringsToFront: true, Platform: winapi.Windows,
	}, menuActions{})
	const before = `Pair again…|false|false ;; Library folder: V:\3DPrinting\Models…|false|false ;; ` +
		`Slicers|false|false ;; --- ;; Open OmniChest 3D|false|false ;; ` +
		`Open the manual|false|false ;; Start with Windows|true|false ;; ` +
		`Bring opened windows to the front|true|false ;; Change server address…|false|false ;; ` +
		`Open log folder|false|false ;; --- ;; OmniChest 3D helper on DESK|false|true ;; ` +
		`Connected as workbench|false|true ;; 0.1.1+abc|false|true ;; --- ;; Quit|false|false`
	if got := menuLines(items); got != before {
		t.Errorf("the Windows menu changed:\n got %s\nwant %s", got, before)
	}
}

// TestADesktopNamesItsOwnTicksAndItems: the start-at-login tick is
// named by the desktop, "Bring opened windows to the front" is only
// where a window can be held back, and "Remove from this computer…" only
// where there is no list of installed programs to remove the helper from.
func TestADesktopNamesItsOwnTicksAndItems(t *testing.T) {
	removed := 0
	other := desktop.Platform{StartAtLogin: "Start at login", RemoveInMenu: true}
	items := buildMenu(menuState{RunsAtLogin: true, Platform: other}, menuActions{Remove: func() { removed++ }})
	if tick := find(t, items, "Start at login"); !tick.Checked {
		t.Error("the tick does not show it is on")
	}
	for _, label := range labels(items) {
		if label == "Start with Windows" || label == "Bring opened windows to the front" {
			t.Errorf("%q is Windows' own: %v", label, labels(items))
		}
	}
	got := labels(items)
	for i, label := range got {
		if label == "Remove from this computer…" && got[i-1] != "Open log folder" {
			t.Errorf("not below Open log folder: %v", got)
		}
	}
	find(t, items, "Remove from this computer…").Do()
	if removed != 1 {
		t.Errorf("the item removed %d times", removed)
	}
	for _, label := range labels(buildMenu(menuState{Platform: winapi.Windows}, menuActions{})) {
		if strings.HasPrefix(label, "Remove") {
			t.Errorf("Windows removes the helper from Settings › Apps, not the menu: %v", label)
		}
	}
}

// sixStates are the states as the server names them, in its order.
var sixStates = []protocol.PrinterState{
	{Key: "printing", Name: "Printing"}, {Key: "paused", Name: "Paused"}, {Key: "trouble", Name: "Needs attention"},
	{Key: "ready", Name: "Ready"}, {Key: "off", Name: "Off"}, {Key: "none", Name: "No live status"},
}

var inStates = protocol.Printers{States: sixStates, Printers: []protocol.Printer{
	{ID: 1, Name: "VCore 3", State: "printing", Online: true, Summary: "Printing 57%", WebURL: "http://192.0.2.74/", Page: "/printers/1"},
	{ID: 2, Name: "Saturn", State: "none", Page: "/printers/2"},
	{ID: 3, Name: "V-Minion", State: "off", Summary: "Offline"},
	{ID: 4, Name: "K1", State: "printing", Online: true, Summary: "Printing 3%", WebURL: "http://192.0.2.75/printer/emergency_stop"},
}}

// One line, Printers, that opens the six states, each with its
// printers; a state with none is greyed.
func TestThePrintersAreOneLineWithTheSixStates(t *testing.T) {
	var opened []string
	items := buildMenu(menuState{Printers: inStates}, menuActions{
		OpenPrinter:  func(page, name string) { opened = append(opened, name+" "+page) },
		OpenTaskPage: func(page string) { opened = append(opened, page) },
	})
	if items[0].Label != "Printers" || !items[1].Separator {
		t.Fatalf("%q", labels(items))
	}
	states := items[0].Children
	if got := strings.Join(labels(states), "|"); got != "Printing (2)|Paused (0)|Needs attention (0)|Ready (0)|Off (1)|No live status (1)" {
		t.Errorf("the states read %q", got)
	}
	for _, state := range states {
		if empty := strings.HasSuffix(state.Label, "(0)"); state.Disabled != empty || (len(state.Children) == 0) != empty {
			t.Errorf("%q: greyed %v, with %q", state.Label, state.Disabled, labels(state.Children))
		}
	}
	printing, off, silent := states[0].Children, states[4].Children, states[5].Children
	if got := strings.Join(append(labels(printing), append(labels(off), labels(silent)...)...), "|"); got !=
		"VCore 3: Printing 57%|K1: Printing 3%|V-Minion: Offline|Saturn" {
		t.Errorf("the printers read %q", got)
	}
	// Its own web page; the tool's page for one without; and none for one
	// that is off or whose address could be anything but a page.
	printing[0].Do()
	silent[0].Do()
	if strings.Join(opened, "|") != "VCore 3 http://192.0.2.74/|/printers/2" {
		t.Errorf("opened %q", opened)
	}
	for _, item := range []desktop.MenuItem{printing[1], off[0]} {
		if !item.Disabled || item.Do != nil {
			t.Errorf("%q can be clicked", item.Label)
		}
	}
}

// On GNOME, which cannot show a menu three deep: each state is a greyed
// heading, its printers on the lines under it.
func TestOnGnomeAStatesPrintersAreLinesUnderIt(t *testing.T) {
	items := buildMenu(menuState{Printers: inStates, Platform: desktop.Platform{PrintersInline: true}},
		menuActions{OpenPrinter: func(string, string) {}, OpenTaskPage: func(string) {}})
	lines := items[0].Children
	want := []string{"Printing (2)", choiceIndent + "VCore 3: Printing 57%", choiceIndent + "K1: Printing 3%", "Paused (0)",
		"Needs attention (0)", "Ready (0)", "Off (1)", choiceIndent + "V-Minion: Offline", "No live status (1)", choiceIndent + "Saturn"}
	if !slices.Equal(labels(lines), want) {
		t.Errorf("%q", labels(lines))
	}
	for _, line := range lines {
		if len(line.Children) != 0 {
			t.Errorf("%q opens a menu", line.Label)
		}
		if heading := !strings.HasPrefix(line.Label, choiceIndent); heading && !line.Disabled {
			t.Errorf("the heading %q can be clicked", line.Label)
		}
	}
	if lines[1].Do == nil || lines[9].Do == nil {
		t.Error("a printer under its heading opens its page")
	}
}

// A server with no printers in use sends the states all the same.
func TestWithoutPrintersThereIsNoPrintersLine(t *testing.T) {
	for _, label := range labels(buildMenu(menuState{Printers: protocol.Printers{States: sixStates}}, menuActions{})) {
		if label == "Printers" {
			t.Error("a Printers line with nothing in it")
		}
	}
}

// The print folders' lines follow the download folder's; a folder's name
// is the server's word, so it is one line whatever it holds.
func TestAPrintFolderHasALineAfterTheDownloadFolder(t *testing.T) {
	var chosen string
	state := menuState{Downloads: &libraryLine{Root: "/d"}, Prints: []libraryLine{{Root: "/p", Label: "Prints"}}}
	do := menuActions{ChooseLibrary: func(root string) { chosen = root }}
	items := buildMenu(state, do)
	after := slices.Index(labels(items), "Download folder: not set…") + 1
	if items[after].Label != "Print folder: not set…" {
		t.Fatalf("%q", labels(items))
	}
	if items[after].Do(); chosen != "/p" {
		t.Errorf("it chooses the folder for %q", chosen)
	}
	state.Prints = append(state.Prints, libraryLine{Root: "/r", Label: "re\nsin", Path: "R:"})
	if lines := labels(buildMenu(state, do)); lines[after] != "Print folder for Prints: not set…" || lines[after+1] != "Print folder for re sin: R:…" {
		t.Errorf("%q", lines)
	}
}
