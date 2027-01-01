package linuxdesk

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"omnichest3d/helper/internal/slicers"
)

// The test desktop's own entries and answers, the translations left out.
const (
	packageEntry = `[Desktop Entry]
Name=PrusaSlicer
Name[de]=PrusaSlicer (de)
GenericName=3D Printing Software
Icon=PrusaSlicer
Exec=prusa-slicer %F
Terminal=false
Type=Application
MimeType=model/stl;application/vnd.ms-3mfdocument;application/prs.wavefront-obj;application/x-amf;
Categories=Graphics;3DGraphics;Engineering;
StartupWMClass=prusa-slicer
`
	gcodeViewerEntry = `[Desktop Entry]
Name=Prusa GCode viewer
Exec=prusa-slicer --gcodeviewer %F
Icon=PrusaSlicer-gcodeviewer
Terminal=false
Type=Application
`
	// GNOME's screen reader, on every Ubuntu desktop.
	screenReaderEntry = `[Desktop Entry]
Type=Application
Name=Orca
Exec=orca
`
	prusaFlatpakEntry = `[Desktop Entry]
Name=PrusaSlicer
Icon=com.prusa3d.PrusaSlicer
Exec=/usr/bin/flatpak run --branch=stable --arch=x86_64 --command=entrypoint --file-forwarding com.prusa3d.PrusaSlicer --single-instance-on-url @@u %u @@
Terminal=false
Type=Application
Actions=GCodeViewer;
X-Flatpak=com.prusa3d.PrusaSlicer

[Desktop Action GCodeViewer]
Exec=/usr/bin/flatpak run --branch=stable --arch=x86_64 --command=entrypoint --file-forwarding com.prusa3d.PrusaSlicer --gcodeviewer @@ %F @@
Name=G-Code Viewer
`
	bambuFlatpakEntry = `[Desktop Entry]
Name=BambuStudio
Icon=com.bambulab.BambuStudio
Exec=/usr/bin/flatpak run --branch=stable --arch=x86_64 --command=entrypoint --file-forwarding com.bambulab.BambuStudio @@u %U @@
Type=Application
X-Flatpak=com.bambulab.BambuStudio
`
	orcaSnapEntry = `[Desktop Entry]
X-SnapInstanceName=orca-slicer
Name=OrcaSlicer
Icon=/snap/orca-slicer/current/meta/gui/icon.svg
X-SnapAppName=orca-slicer
Exec=/snap/bin/orca-slicer %U
Type=Application
`
	lycheeHandlerEntry = `[Desktop Entry]
Type=Application
Name=LycheeSlicer URL Handler
Exec=/tmp/.mount_LycheeDofGfm/opt/Lychee/LycheeSlicer %u
NoDisplay=true
MimeType=x-scheme-handler/lycheeslicer;
`
	flatpakList = "com.bambulab.BambuStudio\t2.9.1 Public Release\tsystem\tflathub\n" +
		"com.prusa3d.PrusaSlicer\t2.9.7\tsystem\tflathub\n"
	snapList = `Name                       Version                         Rev    Tracking         Publisher            Notes
bare                       1.0                             5      latest/stable    canonical**          base
firefox                    157.0.1-1                       9036   latest/stable/…  mozilla**            -
orca-slicer                2.5.0                           2      latest/stable    empanada             -
`
	snapConnections = `Interface               Plug                          Slot                            Notes
desktop                 orca-slicer:desktop           :desktop                        -
gsettings               orca-slicer:gsettings         :gsettings                      -
hardware-observe        orca-slicer:hardware-observe  -                               -
home                    orca-slicer:home              :home                           -
removable-media         orca-slicer:removable-media   -                               -
wayland                 orca-slicer:wayland           :wayland                        -
`
)

func write(t *testing.T, path, text string, mode os.FileMode) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(text), mode); err != nil {
		t.Fatal(err)
	}
}

// testDesktop is the test desktop as it was measured, under a temporary
// folder: Ubuntu's PrusaSlicer, Flathub's PrusaSlicer and Bambu Studio,
// the Snap OrcaSlicer, Cura's AppImage in ~/Applications, and Lychee's
// in ~/Downloads as a browser saves it, not allowed to run.
func testDesktop(t *testing.T) (*finder, string) {
	root := t.TempDir()
	home := filepath.Join(root, "home", "u")
	usr := filepath.Join(root, "usr", "share")
	flatpak := filepath.Join(root, "var", "lib", "flatpak", "exports")
	snapd := filepath.Join(root, "var", "lib", "snapd", "desktop")
	write(t, filepath.Join(usr, "applications", "PrusaSlicer.desktop"), packageEntry, 0o644)
	write(t, filepath.Join(usr, "applications", "PrusaGcodeviewer.desktop"), gcodeViewerEntry, 0o644)
	write(t, filepath.Join(usr, "applications", "orca.desktop"), screenReaderEntry, 0o644)
	write(t, filepath.Join(flatpak, "share", "applications", "com.prusa3d.PrusaSlicer.desktop"), prusaFlatpakEntry, 0o644)
	write(t, filepath.Join(flatpak, "share", "applications", "com.bambulab.BambuStudio.desktop"), bambuFlatpakEntry, 0o644)
	write(t, filepath.Join(flatpak, "bin", "com.prusa3d.PrusaSlicer"), "#!/bin/sh\n", 0o755)
	write(t, filepath.Join(flatpak, "bin", "com.bambulab.BambuStudio"), "#!/bin/sh\n", 0o755)
	write(t, filepath.Join(snapd, "applications", "orca-slicer_orca-slicer.desktop"), orcaSnapEntry, 0o644)
	write(t, filepath.Join(home, ".local", "share", "applications", "lycheeslicer-url-handler.desktop"), lycheeHandlerEntry, 0o644)
	write(t, filepath.Join(home, "Applications", "UltiMaker-Cura-5.14.0-linux-X64.AppImage"), "AI", 0o755)
	write(t, filepath.Join(home, "Downloads", "LycheeSlicer-8.0.5-linux-x86_64.GLIBC-235.AppImage"), "AI", 0o644)
	write(t, filepath.Join(home, "Downloads", "notes.txt"), "", 0o644)

	programs := map[string]bool{"/usr/bin/prusa-slicer": true, "/snap/bin/orca-slicer": true}
	f := &finder{
		home: home,
		entryFolders: []string{
			filepath.Join(home, ".local", "share", "applications"),
			filepath.Join(usr, "applications"),
			filepath.Join(flatpak, "share", "applications"),
			filepath.Join(snapd, "applications"),
		},
		appImages:    appImageFolders(home),
		distribution: "Ubuntu",
		lookPath: func(name string) (string, error) {
			if name == "prusa-slicer" || name == "flatpak" {
				return "/usr/bin/" + name, nil
			}
			return "", errors.New("not found")
		},
		isProgram: func(path string) bool { return programs[path] || files{}.IsProgram(path) },
		exists: func(path string) bool {
			_, err := os.Stat(path)
			return err == nil
		},
		run: func(name string, args ...string) (string, error) {
			switch strings.Join(append([]string{name}, args...), " ") {
			case "flatpak list --app --columns=application,version,installation,origin":
				return flatpakList, nil
			case "snap list":
				return snapList, nil
			case "dpkg-query -S /usr/bin/prusa-slicer":
				return "prusa-slicer: /usr/bin/prusa-slicer\n", nil
			case "dpkg-query -W -f=${Version} prusa-slicer":
				return "2.9.6+dfsg-1build1", nil
			}
			return "", errors.New("not installed")
		},
	}
	return f, root
}

func TestTheTestDesktopsSlicersAreFoundWithTheirForms(t *testing.T) {
	f, root := testDesktop(t)
	found, skipped := f.find()
	flatpakBin := filepath.Join(root, "var", "lib", "flatpak", "exports", "bin")
	want := []slicers.Found{
		{RecipeID: "prusaslicer", Version: "2.9.7", Program: filepath.Join(flatpakBin, "com.prusa3d.PrusaSlicer"),
			AppID: "com.prusa3d.PrusaSlicer", Form: "Flathub", Sandbox: slicers.SandboxFlatpak},
		{RecipeID: "prusaslicer", Version: "2.9.6", Program: "/usr/bin/prusa-slicer", Form: "Ubuntu package"},
		{RecipeID: "cura", Version: "5.14.0",
			Program: filepath.Join(f.home, "Applications", "UltiMaker-Cura-5.14.0-linux-X64.AppImage"), Form: "AppImage"},
		{RecipeID: "orcaslicer", Version: "2.5.0", Program: "/snap/bin/orca-slicer",
			AppID: "orca-slicer", Form: "Snap", Sandbox: slicers.SandboxSnap},
		{RecipeID: "bambustudio", Version: "2.9.1", Program: filepath.Join(flatpakBin, "com.bambulab.BambuStudio"),
			AppID: "com.bambulab.BambuStudio", Form: "Flathub", Sandbox: slicers.SandboxFlatpak},
	}
	if len(found) != len(want) {
		t.Fatalf("found %+v", found)
	}
	for i, w := range want {
		g := found[i]
		if g.RecipeID != w.RecipeID || g.Version != w.Version || g.Program != w.Program ||
			g.AppID != w.AppID || g.Form != w.Form || g.Sandbox != w.Sandbox {
			t.Errorf("%d: %+v\nwant %+v", i, g, w)
		}
	}
	// Lychee is the one thing that looked like a slicer and was passed
	// over: the screen reader, the G-code viewer and Lychee's link
	// handler never looked like one.
	if len(skipped) != 1 || skipped[0].Recipe != "Lychee Slicer" ||
		!strings.Contains(skipped[0].Why, "not allowed to run as a program") {
		t.Fatalf("skipped %+v", skipped)
	}
	list := slicers.Active(found, slicers.Settings{})
	var labels []string
	for _, s := range list {
		labels = append(labels, s.Label())
	}
	if !slices.Equal(labels, []string{"PrusaSlicer 2.9.7, Flathub", "PrusaSlicer G-code Viewer 2.9.7, Flathub", "UltiMaker Cura 5.14.0, AppImage",
		"OrcaSlicer 2.5.0, Snap", "Bambu Studio 2.9.1, Flathub"}) {
		t.Errorf("the tray shows %q", labels)
	}
	if len(list[0].Alternatives) != 2 || list[0].Args[0] != "--single-instance" {
		t.Errorf("PrusaSlicer: %+v", list[0])
	}
}

// Three more slicers, measured on the test desktop: Flathub's OrcaSlicer,
// Creality Print's own Flatpak installed for the user alone, and the
// AppImages SuperSlicer and Creality Print publish, SuperSlicer's with the
// entry its own "desktop integration" wrote - into Flatpak's folder for the
// user, the first in the session's XDG_DATA_DIRS.
const (
	orcaFlatpakEntry = `[Desktop Entry]
Name=OrcaSlicer
Exec=/usr/bin/flatpak run --branch=stable --arch=x86_64 --command=entrypoint --file-forwarding com.orcaslicer.OrcaSlicer @@u %U @@
Type=Application
X-Flatpak=com.orcaslicer.OrcaSlicer
`
	crealityFlatpakEntry = `[Desktop Entry]
Name=CrealityPrint
Exec=/usr/bin/flatpak run --branch=master --arch=x86_64 --command=entrypoint --file-forwarding io.github.crealityofficial.CrealityPrint @@u %U @@
Type=Application
X-Flatpak=io.github.crealityofficial.CrealityPrint
`
	superSlicerIntegrationEntry = `[Desktop Entry]
Name=SuperSlicer
GenericName=3D Printing Software
Icon=SuperSlicer
Exec="%s" %%F
Terminal=false
Type=Application
StartupWMClass=prusa-slicer
`
	superSlicerViewerEntry = `[Desktop Entry]
Name=SuperSlicer G-code Viewer
Exec="%s" --gcodeviewer %%F
Type=Application
`
	// Creality's Flatpak says 6.2.0 of its 7.3.3: what its maker wrote in
	// it, and what Flatpak and the desktop's software centre say too.
	moreFlatpaks = "com.orcaslicer.OrcaSlicer\t2.5.3\tsystem\tflathub\n" +
		"io.github.crealityofficial.CrealityPrint\t6.2.0\tuser\tcrealityprint-origin\n"
)

func TestTheThreeSlicersMeasuredLaterAreFound(t *testing.T) {
	f, root := testDesktop(t)
	userFlatpak := filepath.Join(f.home, ".local", "share", "flatpak", "exports")
	f.entryFolders = append(f.entryFolders, filepath.Join(userFlatpak, "share", "applications"))
	systemFlatpak := filepath.Join(root, "var", "lib", "flatpak", "exports")
	write(t, filepath.Join(systemFlatpak, "share", "applications", "com.orcaslicer.OrcaSlicer.desktop"), orcaFlatpakEntry, 0o644)
	write(t, filepath.Join(systemFlatpak, "bin", "com.orcaslicer.OrcaSlicer"), "#!/bin/sh\n", 0o755)
	write(t, filepath.Join(userFlatpak, "share", "applications", "io.github.crealityofficial.CrealityPrint.desktop"),
		crealityFlatpakEntry, 0o644)
	write(t, filepath.Join(userFlatpak, "bin", "io.github.crealityofficial.CrealityPrint"), "#!/bin/sh\n", 0o755)
	superSlicer := filepath.Join(f.home, "Applications", "SuperSlicer-ubuntu_20.04-2.5.59.13.AppImage")
	creality := filepath.Join(f.home, "Applications", "CrealityPrint-V7.3.3.6465-x86_64-Release.AppImage")
	write(t, superSlicer, "AI", 0o755)
	write(t, creality, "AI", 0o755)
	write(t, filepath.Join(userFlatpak, "share", "applications", "SuperSlicer.desktop"),
		fmt.Sprintf(superSlicerIntegrationEntry, superSlicer), 0o644)
	write(t, filepath.Join(userFlatpak, "share", "applications", "SuperSlicer-gcodeviewer.desktop"),
		fmt.Sprintf(superSlicerViewerEntry, superSlicer), 0o644)
	answer := f.run
	f.run = func(name string, args ...string) (string, error) {
		out, err := answer(name, args...)
		if name == "flatpak" {
			out += moreFlatpaks
		}
		return out, err
	}

	found, _ := f.find()
	list := slicers.Active(found, slicers.Settings{})
	var labels []string
	for _, s := range list {
		labels = append(labels, s.Label())
		if s.ID == "superslicer" && (len(s.Alternatives) != 1 || !slices.Equal(s.Args, []string{"--single-instance"})) {
			t.Errorf("SuperSlicer, found by its folder and by its entry, is one install: %+v", s)
		}
		if s.ID == "crealityprint" && (len(s.Alternatives) != 2 || s.Alternatives[1].InstallLabel() != "6.2.0, Flatpak") {
			t.Errorf("Creality Print's own Flatpak is its other install: %+v", s.Alternatives)
		}
		if s.ID == "orcaslicer" && (len(s.Alternatives) != 2 || s.Alternatives[1].InstallLabel() != "2.5.0, Snap") {
			t.Errorf("OrcaSlicer's Snap is its other install: %+v", s.Alternatives)
		}
	}
	if !slices.Equal(labels, []string{"PrusaSlicer 2.9.7, Flathub", "PrusaSlicer G-code Viewer 2.9.7, Flathub", "UltiMaker Cura 5.14.0, AppImage",
		"OrcaSlicer 2.5.3, Flathub", "Bambu Studio 2.9.1, Flathub", "SuperSlicer 2.5.59.13, AppImage",
		"SuperSlicer G-code Viewer 2.5.59.13, AppImage",
		"Creality Print 7.3.3.6465, AppImage"}) {
		t.Errorf("the tray shows %q", labels)
	}
	for _, install := range found {
		if install.AppID == "io.github.crealityofficial.CrealityPrint" &&
			(install.Program != filepath.Join(userFlatpak, "bin", "io.github.crealityofficial.CrealityPrint") ||
				install.Sandbox != slicers.SandboxFlatpak) {
			t.Errorf("Creality Print's Flatpak is started through Flatpak, for this user: %+v", install)
		}
	}
}

func TestAnEntryTheUserRemovedIsNotFound(t *testing.T) {
	// A user's own entry of the same name hides the system's: how a
	// desktop's menu editor removes one.
	f, _ := testDesktop(t)
	write(t, filepath.Join(f.entryFolders[0], "PrusaSlicer.desktop"), "[Desktop Entry]\nType=Application\nName=PrusaSlicer\nHidden=true\n", 0o644)
	found, skipped := f.find()
	for _, install := range found {
		if install.Program == "/usr/bin/prusa-slicer" {
			t.Fatal("a removed entry was found")
		}
	}
	if !slices.ContainsFunc(skipped, func(s slicers.Skipped) bool { return strings.Contains(s.Why, "Hidden=true") }) {
		t.Errorf("the log does not say why: %+v", skipped)
	}
}

func TestAnEntryWithArgumentsOfItsOwnIsPassedOver(t *testing.T) {
	f, _ := testDesktop(t)
	write(t, filepath.Join(f.entryFolders[0], "chitubox.desktop"),
		"[Desktop Entry]\nType=Application\nName=CHITUBOX\nExec=env QT_QPA_PLATFORM=xcb /opt/chitubox/CHITUBOX %F\n", 0o644)
	_, skipped := f.find()
	if !slices.ContainsFunc(skipped, func(s slicers.Skipped) bool {
		return s.Recipe == "CHITUBOX" && strings.Contains(s.Why, "arguments of its own")
	}) {
		t.Errorf("%+v", skipped)
	}
}

func TestEntriesAreLookedForWhereFlatpakAndSnapPutThem(t *testing.T) {
	bare := entryFolders("/home/u", "/home/u/.local/share", "")
	want := []string{
		"/home/u/.local/share/applications", "/usr/local/share/applications", "/usr/share/applications",
		"/home/u/.local/share/flatpak/exports/share/applications", "/var/lib/flatpak/exports/share/applications",
		"/var/lib/snapd/desktop/applications",
	}
	if !slices.Equal(bare, want) {
		t.Errorf("%q", bare)
	}
	// The test desktop's session, which names them already.
	session := entryFolders("/home/u", "/home/u/.local/share",
		"/home/u/.local/share/flatpak/exports/share:/var/lib/flatpak/exports/share:/usr/local/share/:/usr/share/:/var/lib/snapd/desktop")
	if len(session) != 6 || session[1] != "/home/u/.local/share/flatpak/exports/share/applications" {
		t.Errorf("%q", session)
	}
}

func TestAnExecLineIsSplitAsTheSpecSays(t *testing.T) {
	for exec, want := range map[string][]string{
		"prusa-slicer %F":                    {"prusa-slicer"},
		`"/home/u/My Apps/Cura.AppImage" %F`: {"/home/u/My Apps/Cura.AppImage"},
		`"/a/\"q\"/\$b/\\c" x`:               {`/a/"q"/$b/\c`, "x"},
		"prog 100%% %f":                      {"prog", "100%"},
		"/usr/bin/flatpak run --file-forwarding com.bambulab.BambuStudio @@u %U @@": {
			"/usr/bin/flatpak", "run", "--file-forwarding", "com.bambulab.BambuStudio", "@@u", "@@"},
	} {
		got, err := execArgs(exec)
		if err != nil || !slices.Equal(got, want) {
			t.Errorf("%s: %q %v", exec, got, err)
		}
	}
	for _, bad := range []string{"", "%F", `"unterminated`} {
		if _, err := execArgs(bad); err == nil {
			t.Errorf("%q was read", bad)
		}
	}
	// What the helper writes for itself reads back as it was.
	for _, program := range []string{"/home/u/My Apps/helper", `/home/u/a"b/c$d/e\f/100%/x`, "/home/u/`x`/s\\s"} {
		field, err := execField(program)
		if err != nil {
			t.Fatal(err)
		}
		entry := parseEntry("x", "[Desktop Entry]\nExec="+field+"\n")
		if got, err := execArgs(entry.Keys["Exec"]); err != nil || len(got) != 1 || got[0] != program {
			t.Errorf("%q came back as %q %v", program, got, err)
		}
	}
}

func TestWhatASnapCanReadIsWhatWasMeasured(t *testing.T) {
	const home = "/home/workbench"
	model := "3DPrinting/Models/Anime/Dragon Ball/Torre Marin – Google Drive/LUNA 2-2 FIX.stl"
	for path, want := range map[string]string{
		"/mnt/tower-software/" + model: snapRemovable,
		"/media/u/disk/a.stl":          snapRemovable,
		"/run/media/u/disk/a.stl":      snapRemovable,
		"/run/user/1000/gvfs/smb-share:server=tower,share=software/" + model: "",
		home + "/wostest/a.stl": snapHome,
		// Refused when measured.
		"/run/user/1000/kio-fuse-rPvuwT/smb/editor@tower/software/" + model: "no",
		home + "/.wostest/a.stl": "no",
		// Never measured, so never assumed.
		"/srv/share/a.stl":                        "no",
		"/run/user/1001/gvfs/smb-share:x/a.stl":   "no",
		"/run/user/1000/gvfs/../kio-fuse-x/a.stl": "no",
	} {
		need, ok := snapNeeds(path, home, 1000)
		if !ok {
			need = "no"
		}
		if need != want {
			t.Errorf("%s: %q, want %q", path, need, want)
		}
	}
}

func TestASnapThatCannotReadTheFileSaysWhatToDo(t *testing.T) {
	const home = "/home/workbench"
	plugs := connectedPlugs(snapConnections, "orca-slicer")
	if !plugs["home"] || plugs["removable-media"] || plugs["hardware-observe"] {
		t.Fatalf("%v", plugs)
	}
	mounted := "/mnt/tower-software/3DPrinting/Models/a.stl"
	why := snapRefusal("OrcaSlicer", "orca-slicer", []string{mounted}, home, 1000, plugs)
	if why != "OrcaSlicer (Snap) cannot read this folder. Run `sudo snap connect orca-slicer:removable-media`, or open the share in Files." {
		t.Errorf("%q", why)
	}
	// Once connected, and for a share open in Files, nothing stands in
	// the way.
	plugs["removable-media"] = true
	gvfs := "/run/user/1000/gvfs/smb-share:server=tower,share=software/a.stl"
	if why := snapRefusal("OrcaSlicer", "orca-slicer", []string{mounted, gvfs, home + "/a.stl"}, home, 1000, plugs); why != "" {
		t.Errorf("%q", why)
	}
	// Dolphin's share, which no connection opens.
	kio := "/run/user/1000/kio-fuse-rPvuwT/smb/editor@tower/software/a.stl"
	if why := snapRefusal("OrcaSlicer", "orca-slicer", []string{gvfs, kio}, home, 1000, plugs); !strings.Contains(why, "Open the share in Files") {
		t.Errorf("%q", why)
	}
	// When snap cannot be asked, the slicer is left to try where a
	// connection would do.
	if why := snapRefusal("OrcaSlicer", "orca-slicer", []string{mounted}, home, 1000, nil); why != "" {
		t.Errorf("%q", why)
	}
}

func TestAFlatpakIsHandedItsFilesThroughThePortal(t *testing.T) {
	got := flatpakArgs("com.prusa3d.PrusaSlicer", []string{"--single-instance"}, []string{"/mnt/a b.stl", "/mnt/c.stl"})
	want := []string{"run", "--file-forwarding", "com.prusa3d.PrusaSlicer", "--single-instance", "@@", "/mnt/a b.stl", "/mnt/c.stl", "@@"}
	if !slices.Equal(got, want) {
		t.Errorf("%q", got)
	}
}

func TestTheDistributionIsNamedFromOsRelease(t *testing.T) {
	if got := osName("PRETTY_NAME=\"Ubuntu 26.10\"\nNAME=\"Ubuntu\"\nVERSION_ID=\"26.10\"\n"); got != "Ubuntu" {
		t.Error(got)
	}
	if got := osName("NAME=Fedora Linux\n"); got != "Fedora Linux" {
		t.Error(got)
	}
	if osName("") != "" {
		t.Error("no name, no word")
	}
}

func TestAProgramIsAFileAllowedToRun(t *testing.T) {
	dir := t.TempDir()
	write(t, filepath.Join(dir, "saved.AppImage"), "AI", 0o644)
	write(t, filepath.Join(dir, "allowed.AppImage"), "AI", 0o755)
	if err := os.Symlink(filepath.Join(dir, "allowed.AppImage"), filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]bool{"saved.AppImage": false, "allowed.AppImage": true, "link": true, "": false, "none": false} {
		if got := (files{}).IsProgram(filepath.Join(dir, name)); got != want {
			t.Errorf("%s: %v", name, got)
		}
	}
}
