package slicers

import "testing"

func TestADesktopEntryIsItsSlicerByItsWholeName(t *testing.T) {
	// The names the test desktop's entries carry.
	for name, want := range map[string]string{
		"PrusaSlicer":    "prusaslicer", // Ubuntu's package and Flathub's
		"BambuStudio":    "bambustudio", // Flathub's, without the space
		"bambustudio":    "bambustudio",
		"Bambu Studio":   "bambustudio",
		"OrcaSlicer":     "orcaslicer", // the Snap's and Flathub's
		"UltiMaker Cura": "cura",
		// The AppImage's own, which SuperSlicer's "desktop integration"
		// writes out, and Creality Print's in all three of its forms.
		"SuperSlicer":               "superslicer",
		"CrealityPrint":             "crealityprint",
		"SuperSlicer G-code Viewer": "",
		// GNOME's screen reader, on every Ubuntu desktop.
		"Orca": "",
		// PrusaSlicer's other mode, and Lychee's link handler.
		"Prusa GCode viewer":        "",
		"PrusaSlicer G-code Viewer": "",
		"LycheeSlicer URL Handler":  "",
		"":                          "",
	} {
		if recipe, _ := RecipeForEntry(name); recipe.ID != want {
			t.Errorf("%q is %q, want %q", name, recipe.ID, want)
		}
	}
}

func TestAnAppImageIsItsSlicerByItsFileName(t *testing.T) {
	for name, want := range map[string]string{
		"UltiMaker-Cura-5.14.0-linux-X64.AppImage":           "cura",
		"Ultimaker-Cura-5.2.1-linux.AppImage":                "cura",
		"LycheeSlicer-8.0.5-linux-x86_64.GLIBC-235.AppImage": "lychee",
		// As SuperSlicer's and Creality Print's makers publish them.
		"SuperSlicer-ubuntu_20.04-2.5.59.13.AppImage":                       "superslicer",
		"SuperSlicer-ubuntu_22.04-gtk2-2.7.62.0.AppImage":                   "superslicer",
		"CrealityPrint-V7.3.3.6465-x86_64-Release.AppImage":                 "crealityprint",
		"CrealityPrint-ubuntu2204-V7.2.0.5251-x86_64-Release.AppImage":      "crealityprint",
		"CrealityPrint-ubuntu2404-wayland-V7.2.1.5276-x86_64-Beta.AppImage": "crealityprint",
		"SuperSlicer_2.5.59.13_linux64_240701.tar.zip":                      "",
		"CrealityPrint-Linux-flatpak_V7.3.3-Release_x86_64.flatpak":         "",
		"UVtools_linux-x64_v7.2.5.AppImage":                                 "uvtools",
		"UVtools_linux-arm64_v7.2.5.AppImage":                               "uvtools",
		"Cura.AppImage":                                                     "",
		"UltiMaker-Cura-5.14.0-linux-X64.AppImage.zs-old":                   "",
		"UltiMaker-Cura-5.14.0-linux-X64.zsync":                             "",
	} {
		recipe, _ := RecipeForAppImage(name)
		if recipe.ID != want {
			t.Errorf("%q is %q, want %q", name, recipe.ID, want)
		}
	}
	if VersionIn("LycheeSlicer-8.0.5-linux-x86_64.GLIBC-235.AppImage") != "8.0.5" ||
		VersionIn("2.9.6+dfsg-1build1") != "2.9.6" || VersionIn("2.9.1 Public Release") != "2.9.1" {
		t.Error("versions are not read as the test desktop gave them")
	}
}

func TestAnAppImagesVersionIsTheSlicersOwn(t *testing.T) {
	for name, want := range map[string]string{
		// The Ubuntu release comes first in SuperSlicer's name.
		"SuperSlicer-ubuntu_20.04-2.5.59.13.AppImage":                  "2.5.59.13",
		"SuperSlicer-ubuntu_22.04-gtk2-2.7.62.0.AppImage":              "2.7.62.0",
		"CrealityPrint-V7.3.3.6465-x86_64-Release.AppImage":            "7.3.3.6465",
		"CrealityPrint-ubuntu2204-V7.2.0.5251-x86_64-Release.AppImage": "7.2.0.5251",
		// A pattern without a group: the first dotted number.
		"UltiMaker-Cura-5.14.0-linux-X64.AppImage":           "5.14.0",
		"LycheeSlicer-8.0.5-linux-x86_64.GLIBC-235.AppImage": "8.0.5",
		"UVtools_linux-x64_v7.2.5.AppImage":                  "7.2.5",
	} {
		recipe, ok := RecipeForAppImage(name)
		if !ok {
			t.Fatalf("%q is no slicer", name)
		}
		if got := recipe.Linux.AppImageVersion(name); got != want {
			t.Errorf("%q is %q, want %q", name, got, want)
		}
	}
	// An entry's program that its recipe's pattern does not take.
	superSlicer, _ := RecipeByID("superslicer")
	if superSlicer.Linux.AppImageVersion("SuperSlicer-2.5.59.13.AppImage") != "2.5.59.13" {
		t.Error("a renamed AppImage's version is its first dotted number")
	}
}

func TestALinuxSlicersInstallsAreGatheredNewestFirst(t *testing.T) {
	found, skipped := Gather([]Found{
		{RecipeID: "orcaslicer", Version: "2.5.0", Program: "/snap/bin/orca-slicer", AppID: "orca-slicer", Form: "Snap"},
		{RecipeID: "prusaslicer", Version: "2.9.6", Program: "/usr/bin/prusa-slicer", Form: "Ubuntu package"},
		{RecipeID: "prusaslicer", Version: "2.9.7", Program: "/var/lib/flatpak/exports/bin/com.prusa3d.PrusaSlicer",
			AppID: "com.prusa3d.PrusaSlicer", Form: "Flathub"},
		// One AppImage named by its own entry and found in its folder.
		{RecipeID: "cura", Version: "", Program: "/home/u/Applications/UltiMaker-Cura-5.14.0-linux-X64.AppImage"},
		{RecipeID: "cura", Version: "5.14.0", Program: "/home/u/Applications/UltiMaker-Cura-5.14.0-linux-X64.AppImage"},
		{RecipeID: "crealityprint", Version: "5.1.7", Program: "/home/u/Applications/CrealityPrint.AppImage", From: "x"},
	})
	var got []string
	for _, f := range found {
		got = append(got, f.RecipeID+" "+f.Version)
	}
	want := []string{"prusaslicer 2.9.7", "prusaslicer 2.9.6", "cura 5.14.0", "orcaslicer 2.5.0"}
	if len(got) != len(want) {
		t.Fatalf("%v", got)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("%v, want %v", got, want)
		}
	}
	if len(skipped) != 1 || skipped[0].Recipe != "Creality Print" {
		t.Errorf("Creality Print 5 is another program under the name: %+v", skipped)
	}
}

func TestALinuxSlicerIsLabelledWithItsForm(t *testing.T) {
	flathub := Found{RecipeID: "prusaslicer", Version: "2.9.7", Program: "/p", Form: "Flathub"}
	if flathub.InstallLabel() != "2.9.7, Flathub" {
		t.Error(flathub.InstallLabel())
	}
	if (Found{Version: "7.6.6"}).InstallLabel() != "7.6.6" {
		t.Error("Windows says only the version, as it did")
	}
	if (Found{Form: "Ubuntu package"}).InstallLabel() != "Ubuntu package" {
		t.Error("an install with no version says its form")
	}
	list := Active([]Found{flathub}, Settings{})
	if len(list) != 2 || list[0].Label() != "PrusaSlicer 2.9.7, Flathub" || list[0].Form != "Flathub" ||
		list[1].Label() != "PrusaSlicer G-code Viewer 2.9.7, Flathub" {
		t.Fatalf("%+v", list)
	}
	if (Slicer{Name: "CHITUBOX", Version: "1.9.5"}).Label() != "CHITUBOX 1.9.5" {
		t.Error("a Windows slicer's label changed")
	}
}
