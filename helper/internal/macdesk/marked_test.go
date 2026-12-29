package macdesk

import (
	"strings"
	"testing"
)

// TestAMarkedRunningAppIsNotHandedAMarkedSharesFile: what the test Mac
// showed - PrusaSlicer, downloaded in a browser and already running,
// handed a file from a share opened by its address, opened nothing - is
// said instead, in the person's words; every other case is handed over.
func TestAMarkedRunningAppIsNotHandedAMarkedSharesFile(t *testing.T) {
	mounts := []mount{
		{Point: "/", FSType: "apfs", Source: "/dev/disk3s1s1"},
		{Point: "/Volumes/Software", FSType: "smbfs", Source: "//editor@tower.home/Software", Marked: true},
		{Point: "/Volumes/stl_lib", FSType: "smbfs", Source: "//editor@tower.home/stl_lib"},
		// A share mounted inside a marked one is not marked by it.
		{Point: "/Volumes/Software/Inner", FSType: "smbfs", Source: "//editor@tower.home/Inner"},
	}
	marked := "/Volumes/Software/3DPrinting/Models/Marvel/Barton/Braço_Direito.stl"
	unmarked := "/Volumes/stl_lib/Household/Jade Glass Wind Chimes/Print/jade-glass-wind-chime-base.stl"
	why := markedShareProblem("PrusaSlicer", []string{unmarked, marked}, mounts, true, true)
	want := "PrusaSlicer is open already, and macOS hands it no file from Software, as that share was opened. " +
		"Quit PrusaSlicer, then open the model again."
	if why != want {
		t.Errorf("%q, want %q", why, want)
	}
	if len(why) > 300 {
		t.Error("longer than the 300 characters a failure's detail keeps")
	}
	for _, c := range []struct {
		files              []string
		appMarked, running bool
	}{
		{[]string{marked}, false, true},  // OrcaSlicer, installed without a browser
		{[]string{marked}, true, false},  // started anew, it opens the file
		{[]string{unmarked}, true, true}, // a share Finder or NetFS opened
		{[]string{"/Volumes/Software/Inner/a.stl"}, true, true},
		{[]string{"/tmp/clean.stl"}, true, true},
	} {
		if why := markedShareProblem("PrusaSlicer", c.files, mounts, c.appMarked, c.running); why != "" {
			t.Errorf("%+v: %q", c, why)
		}
	}
	if !strings.Contains(markedShareProblem("Lychee Slicer", []string{"/Volumes/Software/x.stl"}, mounts, true, true), "Quit Lychee Slicer") {
		t.Error("the slicer is not named")
	}
}

// TestAnAppIsNamedWithoutDotApp: what Add a slicer offers, and what a
// refusal calls an app added by hand.
func TestAnAppIsNamedWithoutDotApp(t *testing.T) {
	for program, want := range map[string]string{
		"/Applications/LycheeSlicer.app":                          "LycheeSlicer",
		"/Applications/Original Prusa Drivers/PrusaSlicer.APP/":   "PrusaSlicer",
		"/Users/someone/bin/slicer":                               "slicer",
		"/Applications/UltiMaker Cura.app/Contents/MacOS/Cura.sh": "Cura.sh",
	} {
		if got := appName(program); got != want {
			t.Errorf("%s: %q, want %q", program, got, want)
		}
	}
}
