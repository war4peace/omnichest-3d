package slicers

import (
	"strings"
	"testing"
)

// An OrcaSlicer installed from the Microsoft Store, read with
// Get-AppxPackage. The manifest is rebuilt from what that printed: the
// identity, the one application, and its two extensions.
const (
	orcaFamily   = "OrcaSlicer.OrcaSlicer_3qd7h69xpne0g"
	orcaFullName = "OrcaSlicer.OrcaSlicer_2.4.3.0_x64__3qd7h69xpne0g"
	orcaFolder   = `C:\Program Files\WindowsApps\` + orcaFullName
)

func orcaManifest(executable, entryPoint string) []byte {
	return []byte("\xef\xbb\xbf" + `<?xml version="1.0" encoding="utf-8"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
         xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
         xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities">
  <Identity Name="OrcaSlicer.OrcaSlicer" Publisher="CN=38F7EA55-C73B-4072-B3B2-C8E0EA15BB82"
            Version="2.4.3.0" ProcessorArchitecture="x64" />
  <Applications>
    <Application Id="OrcaSlicer" Executable="` + executable + `" EntryPoint="` + entryPoint + `">
      <Extensions>
        <uap:Extension Category="windows.fileTypeAssociation">
          <uap:FileTypeAssociation Name="orcaslicer-models">
            <uap:SupportedFileTypes>
              <uap:FileType>.3mf</uap:FileType><uap:FileType>.stl</uap:FileType>
              <uap:FileType>.step</uap:FileType><uap:FileType>.stp</uap:FileType>
              <uap:FileType>.gcode</uap:FileType><uap:FileType>.drc</uap:FileType>
            </uap:SupportedFileTypes>
          </uap:FileTypeAssociation>
        </uap:Extension>
        <uap:Extension Category="windows.protocol"><uap:Protocol Name="orcaslicer" /></uap:Extension>
      </Extensions>
    </Application>
  </Applications>
  <Capabilities><rescap:Capability Name="runFullTrust" /></Capabilities>
</Package>`)
}

// storeOrca is a computer with nothing but the Store OrcaSlicer on it -
// which, measured, is a computer with no uninstall entry, no link
// handler and no App Paths entry for it at all.
func storeOrca(manifest []byte, programExists bool) *fakeWindows {
	files := map[string]string{}
	if programExists {
		files[strings.ToLower(orcaFolder+`\orca-slicer.exe`)] = ""
	}
	return &fakeWindows{
		files: files,
		packages: map[string][]Package{
			orcaFamily: {{FullName: orcaFullName, Folder: orcaFolder, Manifest: manifest}},
		},
	}
}

func TestAStoreOrcaSlicerIsFound(t *testing.T) {
	found, skipped := Detect(storeOrca(orcaManifest("orca-slicer.exe", fullTrust), true))
	orca := byID(found, "orcaslicer")
	if len(orca) != 1 {
		t.Fatalf("found %+v, skipped %+v", found, skipped)
	}
	want := Found{
		RecipeID: "orcaslicer",
		Name:     "OrcaSlicer",
		Version:  "2.4.3.0",
		Program:  orcaFolder + `\orca-slicer.exe`,
		AppID:    "OrcaSlicer.OrcaSlicer_3qd7h69xpne0g!OrcaSlicer",
		From:     "Store package " + orcaFullName,
	}
	if orca[0] != want {
		t.Errorf("got  %+v\nwant %+v", orca[0], want)
	}
	if len(skipped) != 0 {
		t.Errorf("nothing should have been passed over: %+v", skipped)
	}
}

func TestAStoreSlicerReachesTheActiveListWithItsAppID(t *testing.T) {
	found := detectOnly(storeOrca(orcaManifest("orca-slicer.exe", fullTrust), true))
	list := Active(found, Settings{})
	if len(list) != 1 || list[0].AppID != "OrcaSlicer.OrcaSlicer_3qd7h69xpne0g!OrcaSlicer" {
		t.Fatalf("got %+v", list)
	}
	if got := list[0].Label(); got != "OrcaSlicer 2.4.3.0" {
		t.Errorf("label %q", got)
	}
	if len(list[0].Args) != 0 {
		t.Errorf("OrcaSlicer takes the path and nothing else, got %q", list[0].Args)
	}
}

func TestAPackageIsPassedOverWithAReason(t *testing.T) {
	cases := []struct {
		name     string
		manifest []byte
		exists   bool
		reason   string
	}{
		{"another program", orcaManifest("launcher.exe", fullTrust), true, "lists launcher.exe, not orca-slicer.exe"},
		{"sandboxed", orcaManifest("orca-slicer.exe", "OrcaSlicer.App"), true, "runs sandboxed"},
		{"program missing", orcaManifest("orca-slicer.exe", fullTrust), false, "does not exist"},
		{"unreadable manifest", nil, true, "could not be read"},
		{"broken manifest", []byte("<Package><Identity"), true, "could not be read"},
		// Out of the package folder, by climbing or by being absolute: the
		// program started has to be the package's own.
		{"climbs out", orcaManifest(`..\..\orca-slicer.exe`, fullTrust), true, "not orca-slicer.exe"},
		{"absolute", orcaManifest(`C:\Tools\orca-slicer.exe`, fullTrust), true, "not orca-slicer.exe"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			found, skipped := Detect(storeOrca(c.manifest, c.exists))
			if len(byID(found, "orcaslicer")) != 0 {
				t.Fatalf("should not have been found: %+v", found)
			}
			if len(skipped) != 1 {
				t.Fatalf("want one reason, got %+v", skipped)
			}
			s := skipped[0]
			if s.Recipe != "OrcaSlicer" || s.Where != "Store package "+orcaFullName || !strings.Contains(s.Why, c.reason) {
				t.Errorf("got %+v, want a reason containing %q", s, c.reason)
			}
		})
	}
}

func TestAStoreInstallAndADesktopInstallAreBothChoices(t *testing.T) {
	src := storeOrca(orcaManifest("orca-slicer.exe", fullTrust), true)
	desktop := `C:\Program Files\OrcaSlicer\orca-slicer.exe`
	src.entries = []UninstallEntry{{
		Key:             `HKLM\...\OrcaSlicer`,
		DisplayName:     "OrcaSlicer",
		DisplayVersion:  "2.3.1",
		InstallLocation: `C:\Program Files\OrcaSlicer`,
	}}
	src.files[strings.ToLower(desktop)] = ""

	orca := byID(detectOnly(src), "orcaslicer")
	if len(orca) != 2 || orca[0].Version != "2.4.3.0" || orca[1].Version != "2.3.1" {
		t.Fatalf("want the Store 2.4.3.0 then the desktop 2.3.1, got %+v", orca)
	}
	if orca[1].AppID != "" {
		t.Errorf("a desktop install is started by its program, not an app id: %+v", orca[1])
	}
	// Choosing the older one picks its way of starting too.
	list := Active(orca, Settings{Chosen: map[string]string{"orcaslicer": desktop}})
	if list[0].Program != desktop || list[0].AppID != "" {
		t.Errorf("choosing the desktop install: %+v", list[0])
	}
}

func TestAFamilyThatIsNotInstalledChangesNothing(t *testing.T) {
	found, skipped := Detect(&fakeWindows{files: map[string]string{}})
	if len(byID(found, "orcaslicer")) != 0 || len(skipped) != 0 {
		t.Errorf("found %+v, skipped %+v", found, skipped)
	}
}

func TestAnUninstallEntryWhoseProgramIsGoneSaysSo(t *testing.T) {
	src := &fakeWindows{
		files: map[string]string{},
		entries: []UninstallEntry{{
			Key:             `HKLM\...\OrcaSlicer`,
			DisplayName:     "OrcaSlicer 2.4.2",
			InstallLocation: `D:\Apps\OrcaSlicer`,
		}},
	}
	_, skipped := Detect(src)
	if len(skipped) != 1 || !strings.Contains(skipped[0].Why, `D:\Apps\OrcaSlicer\orca-slicer.exe does not exist`) {
		t.Fatalf("got %+v", skipped)
	}
	if !strings.Contains(skipped[0].Where, "OrcaSlicer 2.4.2") {
		t.Errorf("the reason should name the entry it is about: %+v", skipped[0])
	}
}

func TestTheMeasuredDesktopSlicersPassNothingOver(t *testing.T) {
	// The measured inventory - three Curas, a stale Lychee entry, CURAND -
	// is all either found or nothing like a slicer. A reason here would be
	// noise in every log.
	if _, skipped := Detect(measuredMachine()); len(skipped) != 0 {
		t.Errorf("%+v", skipped)
	}
}

// The Bambu Studio line rewrote PrusaSlicer's command line and rejects
// --single-instance outright: "Invalid option --single-instance", and
// the slicer never opens (measured on OrcaSlicer 2.4.3.0). The
// PrusaSlicer line and Cura take it.
func TestOnlyTheSlicersThatKnowSingleInstanceAreGivenIt(t *testing.T) {
	takesIt := map[string]bool{"prusaslicer": true, "superslicer": true, "cura": true}
	for _, r := range Recipes {
		has := false
		for _, arg := range r.Args {
			if arg == "--single-instance" {
				has = true
			}
		}
		if has != takesIt[r.ID] {
			t.Errorf("%s: --single-instance given = %v, want %v - the Bambu Studio line rejects it and never opens", r.ID, has, takesIt[r.ID])
		}
	}
}
