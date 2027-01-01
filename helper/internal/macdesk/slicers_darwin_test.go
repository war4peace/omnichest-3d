//go:build darwin

package macdesk

import (
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// TestABinaryInfoPlistIsReadThroughPlutil: an Info.plist made binary by
// macOS's own tool is read as its XML was.
func TestABinaryInfoPlistIsReadThroughPlutil(t *testing.T) {
	path := filepath.Join(t.TempDir(), "Info.plist")
	if err := os.WriteFile(path, measuredPlist(t, "orcaslicer"), 0o644); err != nil {
		t.Fatal(err)
	}
	if out, err := exec.Command(plistProgram, "-convert", "binary1", path).CombinedOutput(); err != nil {
		t.Fatal(string(out), err)
	}
	data, err := os.ReadFile(path)
	if err != nil || !strings.HasPrefix(string(data), "bplist") {
		t.Fatalf("not binary: %q %v", data[:min(len(data), 16)], err)
	}
	info, err := parseInfo(data, plistAsXML)
	if err != nil || info.ID != "com.orcaslicer.OrcaSlicer" || info.Version != "2.5.3" || info.Executable != "OrcaSlicer" {
		t.Errorf("%+v %v", info, err)
	}
}

// TestTheMacsSlicersAreFound: on a Mac with slicers installed, the ones
// HELPER_MAC_SLICERS names, as "prusaslicer 2.9.7,lychee ,…", are the
// ones found, in that order. Run by hand on the test Mac.
func TestTheMacsSlicersAreFound(t *testing.T) {
	want := os.Getenv("HELPER_MAC_SLICERS")
	if want == "" {
		t.Skip("HELPER_MAC_SLICERS names no slicers")
	}
	found, skipped := (&Desktop{}).FindSlicers()
	var got []string
	for _, f := range found {
		got = append(got, f.RecipeID+" "+f.Version)
		if (f.Sandbox != startedAsApp && f.Sandbox != startedWithFiles) || !(files{}).IsProgram(f.Program) {
			t.Errorf("%+v is not an app to start", f)
		}
	}
	if !slices.Equal(got, strings.Split(want, ",")) {
		t.Errorf("found %q, want %q; passed over %+v", got, want, skipped)
	}
	for _, s := range skipped {
		t.Logf("passed over: %+v", s)
	}
}
