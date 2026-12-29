package macdesk

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"omnichest3d/helper/internal/desktop"
)

// TestTheHelpersFilesAreWhereAMacKeepsThem: the settings under
// Application Support, the app in the person's own Applications folder,
// and the program inside it under the app's name.
func TestTheHelpersFilesAreWhereAMacKeepsThem(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	want := map[string]string{
		"DataDir":          filepath.Join(home, "Library", "Application Support", "OmniChest 3D Helper"),
		"InstalledApp":     filepath.Join(home, "Applications", "OmniChest 3D Helper.app"),
		"InstalledProgram": filepath.Join(home, "Applications", "OmniChest 3D Helper.app", "Contents", "MacOS", "OmniChest 3D Helper"),
	}
	got := map[string]string{
		"DataDir": DataDir(), "InstalledApp": InstalledApp(),
		"InstalledProgram": InstalledProgram(),
	}
	for name, path := range want {
		if got[name] != path {
			t.Errorf("%s is %s, want %s", name, got[name], path)
		}
	}
}

// TestTheAppIsFoundFromItsProgram: the installer copies the app its own
// program is inside, wherever macOS started it from - the hidden copy of
// a download included - and nothing that is not an app.
func TestTheAppIsFoundFromItsProgram(t *testing.T) {
	cases := map[string]string{
		"/Users/jo/Applications/OmniChest 3D Helper.app/Contents/MacOS/OmniChest 3D Helper":                           "/Users/jo/Applications/OmniChest 3D Helper.app",
		"/private/var/folders/x/T/AppTranslocation/1234/d/OmniChest 3D Helper.app/Contents/MacOS/OmniChest 3D Helper": "/private/var/folders/x/T/AppTranslocation/1234/d/OmniChest 3D Helper.app",
		"/Users/jo/Downloads/Other.APP/Contents/MacOS/OmniChest 3D Helper":                                            "/Users/jo/Downloads/Other.APP",
	}
	for program, want := range cases {
		if got, ok := BundleOf(program); !ok || got != want {
			t.Errorf("%s: got %q, %v; want %q", program, got, ok, want)
		}
	}
	for _, program := range []string{
		"/Users/jo/go/bin/helper",
		"/Users/jo/Helper/Contents/MacOS/OmniChest 3D Helper",
		"/Users/jo/Helper.app/MacOS/OmniChest 3D Helper",
		"/Users/jo/Helper.app/Contents/Resources/OmniChest 3D Helper",
	} {
		if got, ok := BundleOf(program); ok {
			t.Errorf("%s was taken for an app: %s", program, got)
		}
	}
}

func fakeApp(t *testing.T, dir, marker string) string {
	t.Helper()
	app := filepath.Join(dir, BundleName)
	macOS := filepath.Join(app, "Contents", "MacOS")
	if err := os.MkdirAll(filepath.Join(app, "Contents", "Resources"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(macOS, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(macOS, ProgramName), []byte(marker), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(app, "Contents", "Info.plist"), []byte("<plist/>"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("../Info.plist", filepath.Join(app, "Contents", "Resources", "link")); err != nil {
		t.Fatal(err)
	}
	return app
}

// TestTheAppIsCopiedIntoPlaceWhole: a first install and an update over
// it each leave exactly the new app, its program still allowed to run,
// its links still links, and nothing of the copying beside it.
func TestTheAppIsCopiedIntoPlaceWhole(t *testing.T) {
	root := t.TempDir()
	apps := filepath.Join(root, "Applications")
	dst := filepath.Join(apps, BundleName)

	for _, version := range []string{"first", "second"} {
		src := fakeApp(t, filepath.Join(root, "download-"+version), version)
		if err := replaceApp(src, dst); err != nil {
			t.Fatalf("%s: %v", version, err)
		}
		program := ProgramIn(dst)
		data, err := os.ReadFile(program)
		if err != nil || string(data) != version {
			t.Fatalf("%s: the installed program holds %q (%v)", version, data, err)
		}
		info, _ := os.Stat(program)
		if info.Mode().Perm()&0o111 == 0 {
			t.Errorf("%s: the installed program may not run: %v", version, info.Mode())
		}
		link, err := os.Readlink(filepath.Join(dst, "Contents", "Resources", "link"))
		if err != nil || link != "../Info.plist" {
			t.Errorf("%s: the link is %q (%v)", version, link, err)
		}
		entries, _ := os.ReadDir(apps)
		if len(entries) != 1 || entries[0].Name() != BundleName {
			var names []string
			for _, e := range entries {
				names = append(names, e.Name())
			}
			t.Errorf("%s: Applications holds %v", version, names)
		}
	}
}

// TestOnlyTheHelpersAppIsRemoved: removal names the helper's own app,
// never a folder a broken home folder would put elsewhere.
func TestOnlyTheHelpersAppIsRemoved(t *testing.T) {
	root := t.TempDir()
	other := filepath.Join(root, "Other.app")
	if err := os.Mkdir(other, 0o755); err != nil {
		t.Fatal(err)
	}
	for _, dst := range []string{other, "OmniChest 3D Helper.app", root} {
		if err := removeApp(dst); err == nil {
			t.Errorf("%s was removed", dst)
		}
	}
	if _, err := os.Stat(other); err != nil {
		t.Errorf("another app went: %v", err)
	}
	mine := fakeApp(t, root, "x")
	if err := removeApp(mine); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(mine); err == nil {
		t.Error("the helper's app is still there")
	}
}

// TestAProgramIsAnAppOrAFileAllowedToRun: Add a slicer… takes an app
// or a program, and refuses a folder that only looks like one and a
// file that may not run.
func TestAProgramIsAnAppOrAFileAllowedToRun(t *testing.T) {
	root := t.TempDir()
	app := fakeApp(t, root, "x")
	hollow := filepath.Join(root, "Hollow.app")
	_ = os.Mkdir(hollow, 0o755)
	plain := filepath.Join(root, "notes.txt")
	_ = os.WriteFile(plain, []byte("x"), 0o644)
	tool := filepath.Join(root, "tool")
	_ = os.WriteFile(tool, []byte("x"), 0o755)
	for path, want := range map[string]bool{app: true, tool: true, hollow: false, plain: false, root: false} {
		if got := (files{}).IsProgram(path); got != want {
			t.Errorf("%s: IsProgram %v, want %v", path, got, want)
		}
	}
}

// TestOpeningNeverStartsAFolderThatIsAnApp: a folder named .app is one
// macOS would run when asked to open it, so Open folder shows it instead.
func TestOpeningNeverStartsAFolderThatIsAnApp(t *testing.T) {
	for path, want := range map[string]bool{
		"/Volumes/Software/Pack/Evil.app": true, "/Volumes/Software/Pack/Evil.APP/": true,
		"/Volumes/Software/Pack": false, "/Volumes/Software/Pack.app.zip": false,
	} {
		if got := isApp(path); got != want {
			t.Errorf("%s: isApp %v, want %v", path, got, want)
		}
	}
	for raw, want := range map[string]bool{
		"http://192.0.2.10:9791/computers": true, "https://example.org/x": true,
		"file:///etc/passwd": false, "smb://tower/Software": false, "/Applications": false, "http://": false,
	} {
		if got := openableURL(raw); got != want {
			t.Errorf("%s: openableURL %v, want %v", raw, got, want)
		}
	}
}

// TestTheMenuKeepsItsWordsAndRedrawsOnlyForANewShape: an underscore is
// shown as itself, a control character as a space, and a tick changing
// is no new shape, since every item of a Mac's menu can carry one.
func TestTheMenuKeepsItsWordsAndRedrawsOnlyForANewShape(t *testing.T) {
	if got := menuLabel("stl_lib\tModels\n"); got != "stl_lib Models " {
		t.Errorf("menuLabel gave %q", got)
	}
	ticked := []desktop.MenuItem{{Label: "a", Checked: true}, {Separator: true}, {Label: "b", Children: []desktop.MenuItem{{Label: "c"}}}}
	plain := []desktop.MenuItem{{Label: "x"}, {Separator: true}, {Label: "y", Disabled: true, Children: []desktop.MenuItem{{Label: "z", Checked: true}}}}
	if shape(ticked) != shape(plain) {
		t.Errorf("%q and %q differ by ticks, words and greys only", shape(ticked), shape(plain))
	}
	if shape(ticked) == shape(ticked[:2]) {
		t.Error("a menu one item shorter has the same shape")
	}
}

// TestTheMacsWordsAreItsOwn: the words a person reads on a Mac name the
// menu bar and Finder, and the menu offers what a Mac lacks.
func TestTheMacsWordsAreItsOwn(t *testing.T) {
	if Mac.Name != "darwin" || Mac.FileManager != "Finder" || Mac.TrayPlace != "in the menu bar" {
		t.Errorf("Mac is %+v", Mac)
	}
	if !Mac.RemoveInMenu || Mac.BringToFront || Mac.ChoicesInline || !Mac.OpensShares {
		t.Errorf("the Mac's menu: %+v", Mac)
	}
	if !strings.Contains(Mac.NotFound, "Finder") {
		t.Errorf("NotFound says nothing of Finder: %s", Mac.NotFound)
	}
}

// TestThePathRulesAreLinuxs: a Mac writes paths as Linux does.
func TestThePathRulesAreLinuxs(t *testing.T) {
	p := paths{}
	for _, bad := range []string{"", ".", "..", "a/b", "a\x00b", "a\nb"} {
		if p.CheckSegment(bad) == nil {
			t.Errorf("%q was taken as a name", bad)
		}
	}
	for _, good := range []string{"Braço_Direito.stl", "a:b", `back\slash`, "...", "Vol. 2"} {
		if problem := p.CheckSegment(good); problem != nil {
			t.Errorf("%q was refused: %s", good, problem.Reason)
		}
	}
	if !p.Under("/Volumes/Software/Models/a", "/Volumes/Software/Models") ||
		p.Under("/Volumes/Software/ModelsX/a", "/Volumes/Software/Models") ||
		p.Under("/Volumes/Software/Models", "/Volumes/Software/Models") {
		t.Error("Under is wrong")
	}
}

// TestTheBuildScriptNamesTheAppAsTheHelperDoes: scripts/build-mac-app.sh
// writes the app the helper installs, finds and starts, so the names in
// both have to be the same - the identifier macOS knows the app by, the
// app's folder, the program inside it - and the oldest macOS the
// program is built for has to be the one Info.plist says.
func TestTheBuildScriptNamesTheAppAsTheHelperDoes(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "scripts", "build-mac-app.sh"))
	if errors.Is(err, fs.ErrNotExist) {
		// On the Mac, which is sent helper/ alone to build it.
		t.Skip("scripts/ is not beside helper/ here")
	}
	if err != nil {
		t.Fatal(err)
	}
	script := string(data)
	for _, want := range []string{
		"<string>" + BundleID + "</string>",
		"<key>CFBundleExecutable</key>\n\t<string>" + ProgramName + "</string>",
		`app="$HOME/$remote/out/` + BundleName + `"`,
		`-o "$app/Contents/MacOS/` + ProgramName + `"`,
		"-mmacosx-version-min=13.0",
		"<key>LSMinimumSystemVersion</key>\n\t<string>13.0</string>",
		"<key>LSUIElement</key>\n\t<true/>",
	} {
		if !strings.Contains(script, want) {
			t.Errorf("scripts/build-mac-app.sh does not say %q", want)
		}
	}
}

// The one thing that cures a Mac that goes on refusing a helper it has
// allowed is the switch, so both texts name it and what to do with it.
func TestAMacThatRefusesTheHelperSaysWhichSwitchToTurn(t *testing.T) {
	for _, text := range []string{Mac.Refused.Line, Mac.Refused.Notice, Mac.CannotReach} {
		if !strings.Contains(text, "Local Network") || !strings.Contains(text, "off and on") {
			t.Errorf("does not say which switch to turn off and on: %q", text)
		}
	}
}
