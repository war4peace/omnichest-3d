package winapi

import "testing"

// TestWindowsSaysWhatItSaidBefore: every word desktop.Platform carries is
// the one the helper used on Windows before the program logic was split
// from it, so the split changes nothing a person reads there.
func TestWindowsSaysWhatItSaidBefore(t *testing.T) {
	p := Windows
	checks := []struct{ name, got, want string }{
		{"Name", p.Name, "windows"},
		{"UnnamedComputer", p.UnnamedComputer, "Windows PC"},
		{"TrayPlace", p.TrayPlace, "by the clock"},
		{"FolderExample", "For example " + p.FolderExample + ".", "For example V:\\3DPrinting\\Models or \\\\tower\\stl_lib."},
		{"NotAProgram", p.NotAProgram, "is not a program (.exe)"},
		{"FileManager", p.FileManager, "Explorer"},
		{"StartAtLogin", p.StartAtLogin, "Start with Windows"},
	}
	for _, c := range checks {
		if c.got != c.want {
			t.Errorf("%s is %q, was %q", c.name, c.got, c.want)
		}
	}
	if !p.BringToFront || p.RemoveInMenu {
		t.Errorf("the menu's items changed: %+v", p)
	}
	if len(programPatterns) != 1 || programPatterns[0] != "*.exe" {
		t.Errorf("Add a slicer offers %v", programPatterns)
	}
}
