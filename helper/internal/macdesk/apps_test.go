package macdesk

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"omnichest3d/helper/internal/slicers"
)

// The slicers' Info.plists, as the test Mac's showed them.
var measuredApps = map[string]struct {
	path, recipe, id, version, executable string
}{
	"prusaslicer": {"/Applications/Original Prusa Drivers/PrusaSlicer.app", "prusaslicer", "com.prusa3d.slic3r/", "2.9.7", "PrusaSlicer"},
	"cura":        {"/Applications/UltiMaker Cura.app", "cura", "nl.ultimaker.cura_UltiMaker_Cura", "5.14.0", "UltiMaker-Cura"},
	"bambustudio": {"/Applications/BambuStudio.app", "bambustudio", "com.bambulab.bambu-studio", "02.09.02.62", "BambuStudio"},
	"orcaslicer":  {"/Applications/OrcaSlicer.app", "orcaslicer", "com.orcaslicer.OrcaSlicer", "2.5.3", "OrcaSlicer"},
	"lychee":      {"/Applications/LycheeSlicer.app", "lychee", "co.lychee.lycheeslicer", "", "LycheeSlicer"},
	"chitubox":    {"/Applications/CHITUBOX.app", "chitubox", "com.cbd.chitubox2025", "", "CHITUBOX"},
	"uvtools":     {"/Applications/UVtools.app", "uvtools", "pt.ptrtech.UVtools", "7.2.5", "UVtools"},
}

func measuredPlist(t *testing.T, name string) []byte {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", name+".Info.plist"))
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// TestEachMacAppIsARecipesSlicer: every identifier names a recipe, once;
// the ones measured are the ones the test Mac had.
func TestEachMacAppIsARecipesSlicer(t *testing.T) {
	seen := map[string]bool{}
	withApps := 0
	for _, recipe := range slicers.Recipes {
		if len(recipe.Mac) > 0 {
			withApps++
		}
		for _, id := range recipe.Mac {
			if seen[strings.ToLower(id)] || strings.ContainsAny(id, `"\`) {
				t.Errorf("%q is named twice, or cannot be asked of Spotlight", id)
			}
			seen[strings.ToLower(id)] = true
		}
	}
	if withApps != len(measuredApps) {
		t.Errorf("%d recipes have a Mac identifier; %d were measured", withApps, len(measuredApps))
	}
	for _, app := range measuredApps {
		if recipe, ok := recipeForApp(app.id); !ok || recipe.ID != app.recipe {
			t.Errorf("%q is %q, want %q", app.id, recipe.ID, app.recipe)
		}
	}
	if recipe, ok := recipeForApp("COM.ORCASLICER.ORCASLICER"); !ok || recipe.ID != "orcaslicer" {
		t.Error("an identifier is not taken without regard to case")
	}
	for _, id := range []string{"", "com.prusa3d.slic3r", "com.apple.Safari", "org.videolan.vlc"} {
		if _, ok := recipeForApp(id); ok {
			t.Errorf("%q is taken for a slicer", id)
		}
	}
}

// TestAnInfoPlistIsReadAsEachSlicerWritesIt: the identifier, the version
// as the app shows it (PrusaSlicer's "PrusaSlicer PrusaSlicer-2.9.7"
// read as 2.9.7, Lychee's none, never its CFBundleVersion "1.0") and the
// program.
func TestAnInfoPlistIsReadAsEachSlicerWritesIt(t *testing.T) {
	for name, want := range measuredApps {
		info, err := parseInfo(measuredPlist(t, name), nil)
		if err != nil {
			t.Fatal(name, err)
		}
		if info.ID != want.id || slicers.VersionIn(info.Version) != want.version || info.Executable != want.executable {
			t.Errorf("%s: %+v, want %+v", name, info, want)
		}
	}
}

// TestOnlyTheTopDictionarysStringsAreRead: a key's value that is a list,
// a dictionary, a number or a truth is passed over, and so is anything
// inside one, whatever its keys.
func TestOnlyTheTopDictionarysStringsAreRead(t *testing.T) {
	values, err := plistStrings([]byte(`<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<!-- a comment -->
<dict>
	<key>CFBundleDocumentTypes</key>
	<array><dict><key>CFBundleIdentifier</key><string>not.this</string></dict></array>
	<key>NSAppTransportSecurity</key>
	<dict><key>CFBundleExecutable</key><string>Nor This</string></dict>
	<key>LSRequiresNativeExecution</key><true/>
	<key>CFBundleShortVersionString</key><integer>3</integer>
	<key>CFBundleIdentifier</key>
	<string>com.example.A&amp;B</string>
	<key>CFBundleExecutable</key><string>A &lt;B&gt;</string>
</dict>
</plist>`))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"CFBundleIdentifier": "com.example.A&B", "CFBundleExecutable": "A <B>"}
	if len(values) != len(want) || values["CFBundleIdentifier"] != want["CFBundleIdentifier"] ||
		values["CFBundleExecutable"] != want["CFBundleExecutable"] {
		t.Errorf("%q, want %q", values, want)
	}
	for _, bad := range []string{
		"", "not xml", "<plist><array/></plist>", "<dict><key>a</key></dict>",
		"<plist><dict><key>CFBundleIdentifier</key><string>unended",
	} {
		if _, err := plistStrings([]byte(bad)); !errors.Is(err, errNotAPlist) {
			t.Errorf("%q: %v", bad, err)
		}
	}
}

// TestABinaryInfoPlistIsReadAsXML: macOS's tool turns it into XML first
// (plistAsXML on a Mac); with none, it cannot be read.
func TestABinaryInfoPlistIsReadAsXML(t *testing.T) {
	binary := []byte("bplist00\x01\x02")
	toXML := func(data []byte) ([]byte, error) {
		if string(data) != string(binary) {
			t.Errorf("handed %q", data)
		}
		return measuredPlist(t, "orcaslicer"), nil
	}
	if info, err := parseInfo(binary, toXML); err != nil || info.ID != "com.orcaslicer.OrcaSlicer" {
		t.Errorf("%+v %v", info, err)
	}
	if _, err := parseInfo(binary, nil); !errors.Is(err, errNotAPlist) {
		t.Error(err)
	}
}

// fakeMac is a Mac made up for finding slicers on: apps by path, each an
// Info.plist and the programs in it.
type fakeMac struct {
	home      string
	spotlight map[string][]string
	plists    map[string][]byte
	programs  map[string]bool
}

func (m fakeMac) finder() appFinder {
	return appFinder{
		home:      m.home,
		spotlight: func(id string) []string { return m.spotlight[id] },
		list: func(dir string) []string {
			var names []string
			for app := range m.plists {
				if rel, ok := strings.CutPrefix(app, dir+"/"); ok {
					name, _, _ := strings.Cut(rel, "/")
					if !slices.Contains(names, name) {
						names = append(names, name)
					}
				}
			}
			slices.Sort(names)
			return names
		},
		info: func(app string) ([]byte, error) {
			if !inApplications(app, m.home) {
				panic("read outside Applications: " + app)
			}
			data, ok := m.plists[app]
			if !ok {
				return nil, fs.ErrNotExist
			}
			return data, nil
		},
		isProgram: func(path string) bool { return m.programs[path] },
	}
}

// installed puts the measured app `name` at `path` on the made-up Mac.
func (m fakeMac) installed(t *testing.T, name, path string) {
	m.plists[path] = measuredPlist(t, name)
	m.programs[filepath.Join(path, "Contents", "MacOS", measuredApps[name].executable)] = true
}

func newFakeMac() fakeMac {
	return fakeMac{home: "/Users/someone", spotlight: map[string][]string{},
		plists: map[string][]byte{}, programs: map[string]bool{}}
}

// TestTheSlicersAreFoundAsTheTestMacHasThem: each where it was,
// PrusaSlicer in its folder, found by Spotlight and in the folders
// alike and listed once, in the recipes' order, each started as an app,
// CHITUBOX and UVtools with the files on their command lines; the other apps in
// Applications are nobody's business.
func TestTheSlicersAreFoundAsTheTestMacHasThem(t *testing.T) {
	mac := newFakeMac()
	for name, app := range measuredApps {
		mac.installed(t, name, app.path)
		mac.spotlight[app.id] = []string{app.path}
	}
	mac.plists["/Applications/Safari.app"] = []byte(`<plist><dict><key>CFBundleIdentifier</key><string>com.apple.Safari</string></dict></plist>`)
	mac.plists["/Applications/Utilities/Terminal.app"] = []byte("bplist00")
	found, skipped := mac.finder().find()
	var got []string
	for _, f := range found {
		got = append(got, f.RecipeID+" "+f.Version+" "+f.Program+" "+f.From)
		started := startedAsApp
		if f.RecipeID == "chitubox" || f.RecipeID == "uvtools" {
			started = startedWithFiles
		}
		if f.Sandbox != started || f.AppID != "" || f.Form != "" {
			t.Errorf("%s is not started as an app: %+v", f.Name, f)
		}
	}
	want := []string{
		"prusaslicer 2.9.7 /Applications/Original Prusa Drivers/PrusaSlicer.app Spotlight",
		"cura 5.14.0 /Applications/UltiMaker Cura.app Spotlight",
		"chitubox  /Applications/CHITUBOX.app Spotlight",
		"lychee  /Applications/LycheeSlicer.app Spotlight",
		"uvtools 7.2.5 /Applications/UVtools.app Spotlight",
		"orcaslicer 2.5.3 /Applications/OrcaSlicer.app Spotlight",
		"bambustudio 02.09.02.62 /Applications/BambuStudio.app Spotlight",
	}
	if !slices.Equal(got, want) || len(skipped) != 0 {
		t.Errorf("found\n%s\nwant\n%s\nskipped %+v", strings.Join(got, "\n"), strings.Join(want, "\n"), skipped)
	}

	// Spotlight off: the folders alone find them all.
	mac.spotlight = map[string][]string{}
	found, _ = mac.finder().find()
	if len(found) != len(measuredApps) || found[0].From != "/Applications" {
		t.Errorf("without Spotlight: %+v", found)
	}
}

// TestAnAppNotInApplicationsIsNeverRead: Spotlight names apps in a disk
// image, on a share, in Downloads, and one it still lists after it went;
// none is read, and the log says why for each, by the slicer it looked
// like.
func TestAnAppNotInApplicationsIsNeverRead(t *testing.T) {
	mac := newFakeMac()
	mac.installed(t, "orcaslicer", "/Users/someone/Applications/Slicers/OrcaSlicer.app")
	mac.spotlight["co.lychee.lycheeslicer"] = []string{"/Volumes/LycheeSlicer/LycheeSlicer.app"}
	mac.spotlight["com.prusa3d.slic3r/"] = []string{"/Users/someone/Downloads/PrusaSlicer.app", "/Volumes/Software/Apps/PrusaSlicer.app"}
	mac.spotlight["com.bambulab.bambu-studio"] = []string{"/Applications/BambuStudio.app"}
	mac.spotlight["nl.ultimaker.cura_UltiMaker_Cura"] = []string{"/Applications/../Users/someone/Downloads/Cura.app"}
	found, skipped := mac.finder().find()
	if len(found) != 1 || found[0].Program != "/Users/someone/Applications/Slicers/OrcaSlicer.app" ||
		found[0].From != "/Users/someone/Applications" {
		t.Errorf("found %+v", found)
	}
	var got []string
	for _, s := range skipped {
		got = append(got, s.Recipe+" "+s.Where+": "+s.Why)
	}
	notRead := ": it is not in an Applications folder, so it is not read: move it to Applications"
	want := []string{
		"PrusaSlicer /Users/someone/Downloads/PrusaSlicer.app" + notRead,
		"PrusaSlicer /Volumes/Software/Apps/PrusaSlicer.app" + notRead,
		"UltiMaker Cura /Users/someone/Downloads/Cura.app" + notRead,
		"Lychee Slicer /Volumes/LycheeSlicer/LycheeSlicer.app" + notRead,
		"Bambu Studio /Applications/BambuStudio.app: it is not there any more",
	}
	if !slices.Equal(got, want) {
		t.Errorf("skipped\n%s\nwant\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
}

// TestAnAppThatCannotStartIsPassedOver: one whose program is gone, one
// that names none, one that is another app now: each said, by the slicer
// it is or was; two installs of one slicer, newest first.
func TestAnAppThatCannotStartIsPassedOver(t *testing.T) {
	mac := newFakeMac()
	mac.installed(t, "cura", "/Applications/UltiMaker Cura.app")
	delete(mac.programs, "/Applications/UltiMaker Cura.app/Contents/MacOS/UltiMaker-Cura")
	mac.plists["/Applications/Bambu.app"] = []byte(`<plist><dict><key>CFBundleIdentifier</key>` +
		`<string>com.bambulab.bambu-studio</string><key>CFBundleExecutable</key><string>../../x</string></dict></plist>`)
	mac.plists["/Applications/OrcaSlicer.app"] = []byte(`<plist><dict><key>CFBundleIdentifier</key><string>org.videolan.vlc</string></dict></plist>`)
	mac.spotlight["com.orcaslicer.OrcaSlicer"] = []string{"/Applications/OrcaSlicer.app"}
	mac.installed(t, "prusaslicer", "/Applications/PrusaSlicer.app")
	mac.plists["/Users/someone/Applications/PrusaSlicer.app"] = []byte(strings.ReplaceAll(
		string(measuredPlist(t, "prusaslicer")), "PrusaSlicer-2.9.7<", "PrusaSlicer-2.10.0<"))
	mac.programs["/Users/someone/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"] = true
	found, skipped := mac.finder().find()
	var got []string
	for _, f := range found {
		got = append(got, f.Version+" "+f.Program)
	}
	if !slices.Equal(got, []string{"2.10.0 /Users/someone/Applications/PrusaSlicer.app", "2.9.7 /Applications/PrusaSlicer.app"}) {
		t.Errorf("found %q", got)
	}
	got = nil
	for _, s := range skipped {
		got = append(got, s.Recipe+": "+s.Why)
	}
	want := []string{
		`OrcaSlicer: it is "org.videolan.vlc" now`,
		"Bambu Studio: its Info.plist names no program",
		"UltiMaker Cura: /Applications/UltiMaker Cura.app/Contents/MacOS/UltiMaker-Cura is not a program that can be run",
	}
	if !slices.Equal(got, want) {
		t.Errorf("skipped\n%s\nwant\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
}

// TestOnlyTheApplicationsFoldersAreRead: reading an Info.plist and
// listing a folder happen in the Applications folders alone, links
// followed first, so a link to Downloads or to a share is not read
// through.
func TestOnlyTheApplicationsFoldersAreRead(t *testing.T) {
	home := t.TempDir()
	write := func(path, text string) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	apps := filepath.Join(home, "Applications")
	write(filepath.Join(apps, "Slicers", "Good.app", "Contents", "Info.plist"), "good")
	write(filepath.Join(home, "Downloads", "Bad.app", "Contents", "Info.plist"), "bad")
	if err := os.Symlink(filepath.Join(home, "Downloads", "Bad.app"), filepath.Join(apps, "Linked.app")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(home, "Downloads"), filepath.Join(apps, "Downloads")); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(apps, "Plist.app", "Contents"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(home, "Downloads", "Bad.app", "Contents", "Info.plist"),
		filepath.Join(apps, "Plist.app", "Contents", "Info.plist")); err != nil {
		t.Fatal(err)
	}
	if data, err := readAppPlist(filepath.Join(apps, "Slicers", "Good.app"), home); err != nil || string(data) != "good" {
		t.Errorf("%q %v", data, err)
	}
	for _, app := range []string{
		filepath.Join(home, "Downloads", "Bad.app"), filepath.Join(apps, "Linked.app"),
		filepath.Join(apps, "Downloads", "Bad.app"), filepath.Join(apps, "Plist.app"),
	} {
		if data, err := readAppPlist(app, home); err == nil {
			t.Errorf("%s read: %q", app, data)
		}
	}
	names := listApplications(apps, home)
	slices.Sort(names)
	if !slices.Equal(names, []string{"Downloads", "Linked.app", "Plist.app", "Slicers"}) {
		t.Errorf("%q", names)
	}
	if got := listApplications(filepath.Join(apps, "Slicers"), home); !slices.Equal(got, []string{"Good.app"}) {
		t.Errorf("%q", got)
	}
	for _, dir := range []string{filepath.Join(home, "Downloads"), filepath.Join(apps, "Downloads"), home, "/Volumes"} {
		if got := listApplications(dir, home); got != nil {
			t.Errorf("%s listed: %q", dir, got)
		}
	}
}

// TestAnAppIsHandedTheFilesAlone: `open -a`, the app, the files; never
// Windows' --single-instance, never a name `open` could take for an
// option.
func TestAnAppIsHandedTheFilesAlone(t *testing.T) {
	args, err := appArgs("/Applications/Original Prusa Drivers/PrusaSlicer.app",
		[]string{"/Volumes/Software/a b.stl", "/Volumes/Software/-c.3mf"})
	if err != nil || !slices.Equal(args, []string{"-a", "/Applications/Original Prusa Drivers/PrusaSlicer.app",
		"/Volumes/Software/a b.stl", "/Volumes/Software/-c.3mf"}) {
		t.Errorf("%q %v", args, err)
	}
	for _, c := range []struct {
		app   string
		files []string
	}{
		{"/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer", nil},
		{"/Applications/PrusaSlicer.app", []string{"--single-instance"}},
		{"/Applications/PrusaSlicer.app", []string{"-n"}},
		{"/Applications/PrusaSlicer.app", []string{"model.stl"}},
	} {
		if args, err := appArgs(c.app, c.files); err == nil {
			t.Errorf("%s %q: %q", c.app, c.files, args)
		}
	}
}

// TestAnAppThatIgnoresHandedFilesGetsThemAsArguments: CHITUBOX starts
// again with the files on its command line, and the same paths are refused.
func TestAnAppThatIgnoresHandedFilesGetsThemAsArguments(t *testing.T) {
	const app = "/Applications/CHITUBOX.app"
	files := []string{"/Volumes/Software/a b.stl", "/Volumes/Software/-c.ctb"}
	args, err := openArgs(startedWithFiles, app, files)
	if err != nil || !slices.Equal(args, []string{"-n", "-a", app, "--args", files[0], files[1]}) {
		t.Errorf("%q %v", args, err)
	}
	if args, err := openArgs(startedAsApp, app, files); err != nil || args[0] != "-a" {
		t.Errorf("%q %v", args, err)
	}
	for _, c := range []struct{ sandbox, app, file string }{
		{startedWithFiles, app, "-n"},
		{startedWithFiles, app + "/Contents/MacOS/CHITUBOX", files[0]},
		{"", app, files[0]},
		{slicers.SandboxFlatpak, app, files[0]},
	} {
		if args, err := openArgs(c.sandbox, c.app, []string{c.file}); err == nil {
			t.Errorf("%+v: %q", c, args)
		}
	}
}
