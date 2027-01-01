package slicers

import (
	"regexp"
	"slices"
	"strings"
	"testing"
)

// fakeWindows is a measured inventory, plus the quirks other installers
// are known to produce.
type fakeWindows struct {
	entries   []UninstallEntry
	schemes   map[string]string
	appPaths  map[string]string
	vendors   map[string]string
	files     map[string]string // lower-case path -> version
	canonical map[string]string
	packages  map[string][]Package // family -> installed packages
}

func (f *fakeWindows) Packages(family string) []Package { return f.packages[family] }

// detectOnly is Detect without the reasons, for the tests about what is
// found.
func detectOnly(src Source) []Found {
	found, _ := Detect(src)
	return found
}

func (f *fakeWindows) UninstallEntries() []UninstallEntry { return f.entries }
func (f *fakeWindows) SchemeCommand(s string) string      { return f.schemes[s] }
func (f *fakeWindows) AppPath(p string) string            { return f.appPaths[p] }
func (f *fakeWindows) VendorInstallDir(k string) string   { return f.vendors[k] }
func (f *fakeWindows) FileExists(p string) bool {
	_, ok := f.files[strings.ToLower(p)]
	return ok
}
func (f *fakeWindows) FileVersion(p string) string { return f.files[strings.ToLower(p)] }
func (f *fakeWindows) CanonicalPath(p string) string {
	if c, ok := f.canonical[strings.ToLower(p)]; ok {
		return c
	}
	return p
}

func measuredMachine() *fakeWindows {
	return &fakeWindows{
		entries: []UninstallEntry{
			{Key: "PrusaSlicer", DisplayName: "PrusaSlicer", DisplayVersion: "2.9.6",
				DisplayIcon: `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe,0`},
			{Key: "Cura 5.13.0", DisplayName: "UltiMaker Cura 5.13.0", DisplayVersion: "5.13.0",
				DisplayIcon: `"C:\Program Files\UltiMaker Cura 5.13.0\UltiMaker-Cura.exe"`},
			{Key: "Cura 5.7.1", DisplayName: "UltiMaker Cura 5.7.1", DisplayVersion: "5.7.1",
				DisplayIcon: `C:\Program Files\UltiMaker Cura 5.7.1\UltiMaker-Cura.exe`},
			{Key: "Cura 5.5.0", DisplayName: "UltiMaker Cura 5.5.0", DisplayVersion: "5.5.0",
				DisplayIcon: `C:\Program Files\UltiMaker Cura 5.5.0\UltiMaker-Cura.exe`},
			// No version anywhere but the folder, which has two spaces.
			{Key: "CHITUBOX", DisplayName: "CHITUBOX", InstallLocation: `C:\Program Files\CHITUBOX  V1.9.5`},
			// The current Lychee, whose icon is not a program.
			{Key: "Lychee7", DisplayName: "LycheeSlicer - 7.6.6", DisplayVersion: "7.6.6.0",
				DisplayIcon: `C:\Program Files\LycheeSlicer\logo.ico`},
			// A stale entry beside it, pointing at the same program.
			{Key: "Lychee6", DisplayName: "LycheeSlicer 6.0.2", DisplayVersion: "6.0.2",
				DisplayIcon: `C:\Program Files\LycheeSlicer\LycheeSlicer.exe`},
			// NVIDIA's CUDA libraries, which a "cura" name filter matched.
			{Key: "CURAND1", DisplayName: "CURAND Runtime 12.3", DisplayVersion: "12.3", Publisher: "NVIDIA"},
			{Key: "CURAND2", DisplayName: "CURAND Development 12.4", DisplayVersion: "12.4", Publisher: "NVIDIA"},
			{Key: "PrusaGcode", DisplayName: "PrusaSlicer G-code Viewer", DisplayVersion: "2.9.6",
				DisplayIcon: `C:\Program Files\Prusa3D\PrusaSlicer\prusa-gcodeviewer.exe`},
		},
		schemes: map[string]string{
			"cura":         `"C:\Program Files\UltiMaker Cura 5.7.1\UltiMaker-Cura.exe" "%1"`,
			"slicer":       `"C:\Program Files\UltiMaker Cura 5.7.1\UltiMaker-Cura.exe" "%1"`,
			"lycheeslicer": `"C:\Program Files\LycheeSlicer\LycheeSlicer.exe" "%1"`,
			"prusaslicer":  `"C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe" "--single-instance" "%1"`,
		},
		appPaths: map[string]string{},
		vendors:  map[string]string{},
		files: map[string]string{
			`c:\program files\prusa3d\prusaslicer\prusa-slicer.exe`:      "2.9.6.0",
			`c:\program files\prusa3d\prusaslicer\prusa-gcodeviewer.exe`: "2.9.6.0",
			`c:\program files\ultimaker cura 5.13.0\ultimaker-cura.exe`:  "5.13.0",
			`c:\program files\ultimaker cura 5.7.1\ultimaker-cura.exe`:   "5.7.1",
			`c:\program files\ultimaker cura 5.5.0\ultimaker-cura.exe`:   "5.5.0",
			`c:\program files\chitubox  v1.9.5\chitubox.exe`:             "",
			`c:\program files\lycheeslicer\lycheeslicer.exe`:             "",
		},
	}
}

func byID(found []Found, id string) []Found {
	var out []Found
	for _, f := range found {
		if f.RecipeID == id {
			out = append(out, f)
		}
	}
	return out
}

func TestDetectOnAMeasuredMachine(t *testing.T) {
	found, _ := Detect(measuredMachine())

	prusa := byID(found, "prusaslicer")
	if len(prusa) != 1 || prusa[0].Program != `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe` || prusa[0].Version != "2.9.6" {
		t.Fatalf("PrusaSlicer: %+v", prusa)
	}

	cura := byID(found, "cura")
	if len(cura) != 3 {
		t.Fatalf("three Curas are installed: %+v", cura)
	}
	if cura[0].Version != "5.13.0" {
		t.Errorf("the newest Cura comes first, got %q", cura[0].Version)
	}

	chitubox := byID(found, "chitubox")
	if len(chitubox) != 1 || chitubox[0].Program != `C:\Program Files\CHITUBOX  V1.9.5\CHITUBOX.exe` {
		t.Fatalf("CHITUBOX: %+v", chitubox)
	}
	if chitubox[0].Version != "1.9.5" {
		t.Errorf("CHITUBOX's version is only in its folder name, got %q", chitubox[0].Version)
	}

	lychee := byID(found, "lychee")
	if len(lychee) != 1 {
		t.Fatalf("the stale 6.0.2 entry points at the same program: %+v", lychee)
	}
	if lychee[0].Version != "7.6.6.0" {
		t.Errorf("the newer entry wins, got %q", lychee[0].Version)
	}
	if lychee[0].Program != `C:\Program Files\LycheeSlicer\LycheeSlicer.exe` {
		t.Errorf("a .ico icon still names the folder, got %q", lychee[0].Program)
	}

	for _, f := range found {
		if strings.Contains(strings.ToLower(f.Program), "gcodeviewer") {
			t.Error("the G-code viewer is not a slicer")
		}
	}
	if len(byID(found, "orcaslicer")) != 0 {
		t.Error("nothing Orca is installed on that machine")
	}
}

func TestCurandIsNotCura(t *testing.T) {
	src := measuredMachine()
	// Leave only NVIDIA's entries, and make a program exist for them.
	src.entries = []UninstallEntry{
		{Key: "CURAND", DisplayName: "CURAND Runtime 12.3", InstallLocation: `C:\NVIDIA`},
	}
	src.schemes = map[string]string{}
	src.files[`c:\nvidia\ultimaker-cura.exe`] = "12.3"
	if found := byID(detectOnly(src), "cura"); len(found) != 0 {
		t.Errorf("CURAND matched Cura: %+v", found)
	}
}

func TestAProgramThatIsNotThereIsNotFound(t *testing.T) {
	src := measuredMachine()
	delete(src.files, `c:\program files\chitubox  v1.9.5\chitubox.exe`)
	if found := byID(detectOnly(src), "chitubox"); len(found) != 0 {
		t.Errorf("an entry whose program is gone: %+v", found)
	}
}

func TestInstallerQuirks(t *testing.T) {
	src := &fakeWindows{
		entries: []UninstallEntry{
			// CPack's NSIS template can write the install folder twice.
			{Key: "Orca", DisplayName: "OrcaSlicer 2.3.0", DisplayVersion: "2.3.0",
				DisplayIcon: `C:\Program Files\OrcaSlicer\C:\Program Files\OrcaSlicer\orca-slicer.exe`},
			// Creality Print sets no icon name at all, so it is a folder.
			{Key: "CrealityPrint-7", DisplayName: "Creality Print 7.2", DisplayVersion: "7.2.0",
				DisplayIcon: `C:\Program Files\Creality\Creality Print 7.2`},
			// An MSI's cached icon is a real program, but the wrong one.
			{Key: "{GUID}", DisplayName: "SuperSlicer 2.5.59", DisplayVersion: "2.5.59",
				DisplayIcon: `C:\Windows\Installer\{GUID}\SuperSlicerIcon.exe`},
			// Only an uninstaller path to go on.
			{Key: "Snapmaker_Orca", DisplayName: "Snapmaker Orca",
				UninstallString: `"C:\Program Files\Snapmaker Orca\uninst.exe"`},
			// A version in the name and nowhere else.
			{Key: "Elegoo", DisplayName: "ElegooSlicer 1.2.3",
				InstallLocation: `C:\Program Files\ElegooSlicer`},
		},
		schemes:  map[string]string{},
		appPaths: map[string]string{"qidi-studio.exe": `"C:\Program Files\QIDI Studio\qidi-studio.exe"`},
		vendors:  map[string]string{"SuperSlicer": `C:\Program Files\SuperSlicer`},
		files: map[string]string{
			`c:\program files\orcaslicer\orca-slicer.exe`:                    "2.3.0.0",
			`c:\program files\creality\creality print 7.2\crealityprint.exe`: "7.2.0",
			`c:\windows\installer\{guid}\supersliceicon.exe`:                 "1.0",
			`c:\program files\superslicer\superslicer.exe`:                   "2.5.59",
			`c:\program files\snapmaker orca\snapmaker-orca.exe`:             "2.1.0",
			`c:\program files\elegooslicer\elegoo-slicer.exe`:                "",
			`c:\program files\qidi studio\qidi-studio.exe`:                   "1.5.0",
		},
	}
	found, _ := Detect(src)
	want := map[string]string{
		"orcaslicer":    `C:\Program Files\OrcaSlicer\orca-slicer.exe`,
		"crealityprint": `C:\Program Files\Creality\Creality Print 7.2\CrealityPrint.exe`,
		"superslicer":   `C:\Program Files\SuperSlicer\superslicer.exe`,
		"snapmakerorca": `C:\Program Files\Snapmaker Orca\snapmaker-orca.exe`,
		"elegooslicer":  `C:\Program Files\ElegooSlicer\elegoo-slicer.exe`,
		"qidistudio":    `C:\Program Files\QIDI Studio\qidi-studio.exe`,
	}
	for id, program := range want {
		got := byID(found, id)
		if len(got) != 1 || got[0].Program != program {
			t.Errorf("%s: %+v, want %q", id, got, program)
		}
	}
	if got := byID(found, "elegooslicer"); len(got) == 1 && got[0].Version != "1.2.3" {
		t.Errorf("the version in the name should be used, got %q", got[0].Version)
	}
}

func TestCrealityPrintBeforeSixIsADifferentProgram(t *testing.T) {
	src := &fakeWindows{
		entries: []UninstallEntry{{Key: "CrealityPrint", DisplayName: "Creality Print 5.1", DisplayVersion: "5.1.0",
			InstallLocation: `C:\Program Files\Creality\Creality Print 5.1`}},
		schemes: map[string]string{}, appPaths: map[string]string{}, vendors: map[string]string{},
		files: map[string]string{`c:\program files\creality\creality print 5.1\crealityprint.exe`: "5.1.0"},
	}
	if found := byID(detectOnly(src), "crealityprint"); len(found) != 0 {
		t.Errorf("%+v", found)
	}
}

func TestTheProgramIsSpelledAsWindowsSpellsIt(t *testing.T) {
	// The PrusaSlicer family finds a running window by hashing the path
	// it was started with, so the spelling has to be the on-disk one.
	src := measuredMachine()
	src.entries = []UninstallEntry{{Key: "P", DisplayName: "PrusaSlicer", DisplayVersion: "2.9.6",
		DisplayIcon: `c:\program files\prusa3d\prusaslicer\PRUSA-SLICER.EXE`}}
	src.files[`c:\program files\prusa3d\prusaslicer\prusa-slicer.exe`] = "2.9.6.0"
	src.schemes = map[string]string{}
	src.canonical = map[string]string{
		`c:\program files\prusa3d\prusaslicer\prusa-slicer.exe`: `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe`,
	}
	found := byID(detectOnly(src), "prusaslicer")
	if len(found) != 1 || found[0].Program != `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe` {
		t.Fatalf("%+v", found)
	}
}

func TestActiveUsesTheNewestUnlessOneIsChosen(t *testing.T) {
	found, _ := Detect(measuredMachine())
	active := Active(found, Settings{})
	var cura Slicer
	for _, s := range active {
		if s.ID == "cura" {
			cura = s
		}
	}
	if cura.Version != "5.13.0" || len(cura.Alternatives) != 3 || !cura.Enabled {
		t.Fatalf("%+v", cura)
	}
	if cura.Args[0] != "--single-instance" {
		t.Error("Cura is always started with --single-instance")
	}

	settings := Settings{}.Choose("cura", `C:\Program Files\UltiMaker Cura 5.7.1\UltiMaker-Cura.exe`)
	settings = settings.SetEnabled("lychee", false)
	active = Active(found, settings)
	for _, s := range active {
		switch s.ID {
		case "cura":
			if s.Version != "5.7.1" {
				t.Errorf("the chosen version should be used, got %q", s.Version)
			}
		case "lychee":
			if s.Enabled {
				t.Error("a disabled slicer is not reported")
			}
		}
	}
}

func TestCustomSlicers(t *testing.T) {
	custom := NewCustom("My Slicer!", `C:\Tools\slic3r.exe`, Resin, nil, nil)
	if custom.ID != "custom-my-slicer" {
		t.Fatal(custom.ID)
	}
	if len(custom.Formats) == 0 || custom.Technologies[0] != Resin {
		t.Fatal(custom)
	}
	second := NewCustom("My Slicer!", `C:\Tools\other.exe`, FDM, nil, []Custom{custom})
	if second.ID != "custom-my-slicer-2" {
		t.Fatal(second.ID)
	}
	clash := NewCustom("cura", `C:\Tools\cura-fork.exe`, FDM, nil, nil)
	if clash.ID == "cura" {
		t.Fatal("a custom slicer must not take a recipe's id")
	}

	settings := Settings{Custom: []Custom{custom, second}}
	active := Active(nil, settings)
	if len(active) != 2 || !active[0].Custom || active[0].ID != custom.ID {
		t.Fatalf("%+v", active)
	}
	settings = settings.RemoveCustom(custom.ID)
	if active = Active(nil, settings); len(active) != 1 || active[0].ID != second.ID {
		t.Fatalf("%+v", active)
	}
}

func TestEveryRecipeIdIsOneTheServerAccepts(t *testing.T) {
	// The server's wait body requires ^[a-z0-9][a-z0-9._-]{0,63}$.
	seen := map[string]bool{}
	for _, recipe := range Recipes {
		if seen[recipe.ID] {
			t.Errorf("%s twice", recipe.ID)
		}
		seen[recipe.ID] = true
		if recipe.ID == "" || recipe.ID[0] < 'a' || recipe.ID[0] > 'z' {
			t.Errorf("%q must start with a letter", recipe.ID)
		}
		for _, r := range recipe.ID {
			if !strings.ContainsRune("abcdefghijklmnopqrstuvwxyz0123456789._-", r) {
				t.Errorf("%q has %q in it", recipe.ID, r)
			}
		}
		if len(recipe.Programs) == 0 || len(recipe.Formats) == 0 || len(recipe.Technologies) == 0 {
			t.Errorf("%s is incomplete", recipe.ID)
		}
		formats := recipe.Formats
		if viewer := recipe.Viewer; viewer != nil {
			if seen[viewer.ID] || viewer.Name == "" || len(viewer.Args) == 0 || len(viewer.Formats) == 0 {
				t.Errorf("%s: its viewer %+v", recipe.ID, viewer)
			}
			seen[viewer.ID] = true
			formats = append(append([]string{}, formats...), viewer.Formats...)
		}
		named := map[string]bool{}
		for _, format := range formats {
			if !acceptedFormat.MatchString(format) || named[format] {
				t.Errorf("%s: format %q", recipe.ID, format)
			}
			named[format] = true
			if format == "ini" || format == "json" || format == "xml" {
				t.Errorf("%s: %q is neither a model nor a sliced file", recipe.ID, format)
			}
		}
		if len(formats) > 96 {
			t.Errorf("%s: %d formats, and the server takes 96", recipe.ID, len(formats))
		}
	}
}

// acceptedFormat is the server's own rule (routes_helper_api.py).
var acceptedFormat = regexp.MustCompile(`^[a-z0-9]{1,10}(\.[a-z0-9]{1,10})?$`)

// TestASlicersViewerIsTheSameInstallation: PrusaSlicer's G-code Viewer is
// found with PrusaSlicer, is the installation chosen for it, has its own
// argument and its own tick, and no list of installations.
func TestASlicersViewerIsTheSameInstallation(t *testing.T) {
	found := []Found{
		{RecipeID: "prusaslicer", Name: "PrusaSlicer", Version: "2.9.7", AppID: "com.prusa3d.PrusaSlicer", Program: "/flatpak/prusa", Form: "Flathub", Sandbox: SandboxFlatpak},
		{RecipeID: "prusaslicer", Name: "PrusaSlicer", Version: "2.9.6", Program: "/usr/bin/prusa-slicer", Form: "Ubuntu package"},
	}
	active := Active(found, Settings{})
	if len(active) != 2 || active[1].ID != "prusa-gcodeviewer" || active[1].AppID != "com.prusa3d.PrusaSlicer" || active[1].Sandbox != SandboxFlatpak {
		t.Fatalf("%+v", active)
	}
	viewer := active[1]
	if viewer.Label() != "PrusaSlicer G-code Viewer 2.9.7, Flathub" || len(viewer.Alternatives) != 0 {
		t.Errorf("%q, %+v", viewer.Label(), viewer.Alternatives)
	}
	if len(viewer.Args) != 1 || viewer.Args[0] != "--gcodeviewer" {
		t.Errorf("%q", viewer.Args)
	}
	for _, format := range []string{"gcode", "bgcode"} {
		if !slices.Contains(viewer.Formats, format) || slices.Contains(active[0].Formats, format) {
			t.Errorf("%s: viewer %q, slicer %q", format, viewer.Formats, active[0].Formats)
		}
	}

	active = Active(found, Settings{}.Choose("prusaslicer", "/usr/bin/prusa-slicer").SetEnabled("prusa-gcodeviewer", false))
	if active[1].Program != "/usr/bin/prusa-slicer" || active[1].Sandbox != "" || active[1].Enabled || !active[0].Enabled {
		t.Errorf("%+v", active)
	}
	if len(Active(nil, Settings{})) != 0 {
		t.Error("a viewer without its slicer")
	}
}

func TestOnlyAnExeIsAWindowsProgram(t *testing.T) {
	// the file dialog's *.exe filter is not a check, because a name can be
	// typed into it. Windows' IsProgram is this rule, asked before a
	// custom slicer is added and again before one is started.
	for _, program := range []string{`C:\tools\slice.cmd`, `C:\tools\slice.bat`, `C:\tools\slice`, ""} {
		if Runnable(program) {
			t.Errorf("%q was taken for a program", program)
		}
	}
	if !Runnable(`C:\tools\slice.EXE`) {
		t.Error("an .exe is what this is for, whatever its case")
	}
}

// TestAddASlicerOffersWhatTheServerAccepts: models, and the sliced files of
// its kind of printer, each once; the defaults are among them.
func TestAddASlicerOffersWhatTheServerAccepts(t *testing.T) {
	for technology, want := range map[string][]string{FDM: {"stl", "gcode", "bgcode", Sliced3MF}, Resin: {"stl", "lys", "ctb", "goo"}} {
		offered := OfferedFormats(technology)
		seen := map[string]bool{}
		for _, format := range offered {
			if seen[format] || !acceptedFormat.MatchString(format) {
				t.Errorf("%s: %q", technology, format)
			}
			seen[format] = true
		}
		for _, format := range append(want, FormatsFor(technology)...) {
			if !seen[format] {
				t.Errorf("%s: %q is not offered", technology, format)
			}
		}
	}
	if slices.Contains(OfferedFormats(FDM), "ctb") || slices.Contains(OfferedFormats(Resin), "gcode") {
		t.Error("the other kind's sliced files are offered")
	}
}

// TestUVtoolsIsFoundByItsInstaller: its .msi writes the folder into the
// uninstall entry, and into its own key. Found by either, and once by both.
func TestUVtoolsIsFoundByItsInstaller(t *testing.T) {
	const program = `C:\Program Files\UVtools\UVtools.exe`
	entry := UninstallEntry{Key: "{2A6F}", DisplayName: "UVtools", DisplayVersion: "7.2.5", Publisher: "PTRTECH",
		InstallLocation: `C:\Program Files\UVtools\`}
	vendor := map[string]string{"UVtools": `C:\Program Files\UVtools\`}
	files := map[string]string{strings.ToLower(program): "7.2.5.0"}
	for name, src := range map[string]*fakeWindows{
		"both":              {entries: []UninstallEntry{entry}, vendors: vendor, files: files},
		"the uninstall one": {entries: []UninstallEntry{entry}, files: files},
		"its own key":       {vendors: vendor, files: files},
	} {
		found := detectOnly(src)
		if len(found) != 1 || found[0].RecipeID != "uvtools" || found[0].Program != program || !strings.HasPrefix(found[0].Version, "7.2.5") {
			t.Errorf("%s: %+v", name, found)
		}
	}
	recipe, _ := RecipeByID("uvtools")
	for _, format := range []string{"ctb", "photon", "pwmx", "sl1", "goo", "pm7", "nanodlp"} {
		if !slices.Contains(recipe.Formats, format) {
			t.Errorf("no .%s", format)
		}
	}
	for _, format := range []string{"stl", "3mf", "gcode", "zip", "png"} {
		if slices.Contains(recipe.Formats, format) {
			t.Errorf("a .%s is no sliced resin file", format)
		}
	}
}
