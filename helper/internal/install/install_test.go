package install

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

var (
	older  = Build{Version: "0.0.1+aaa", Time: time.Date(2026, 9, 1, 12, 0, 0, 0, time.UTC)}
	newest = Build{Version: "0.0.1+bbb", Time: time.Date(2026, 9, 17, 12, 0, 0, 0, time.UTC)}
)

const (
	installed = `C:\Users\workbench\AppData\Local\Programs\OmniChest 3D Helper\OmniChest3D-Helper.exe`
	downloads = `C:\Users\workbench\Downloads\OmniChest3D-Helper.exe`
)

func TestDecide(t *testing.T) {
	cases := []struct {
		name      string
		exe       string
		installed *Build
		this      Build
		running   bool
		want      Action
	}{
		{"the installed copy starting normally", installed, &newest, newest, false, Run},
		{"the same path, spelled differently", `c:\users\workbench\appdata\local\programs\omnichest 3d helper\omnichest3d-helper.exe`, &newest, newest, false, Run},
		{"started twice", installed, &newest, newest, true, AlreadyRunning},
		{"a fresh download, nothing installed", downloads, nil, newest, false, Install},
		{"a newer download", downloads, &older, newest, false, Update},
		{"a newer download while it runs", downloads, &older, newest, true, Update},
		{"the same build, run again from Downloads", downloads, &newest, newest, false, StartInstalled},
		{"the same build while it runs", downloads, &newest, newest, true, AlreadyRunning},
		{"an older download", downloads, &newest, older, false, Downgrade},
	}
	for _, c := range cases {
		if got := Decide(c.exe, installed, c.installed, c.this, c.running); got != c.want {
			t.Errorf("%s: got %v, want %v", c.name, got, c.want)
		}
	}
}

func TestAnOlderVersionBuiltLaterIsADowngradeNotAnUpdate(t *testing.T) {
	// Build time used to outrank version, and every build is
	// byte-different because its time is stamped in. An installed 0.0.2
	// against a 0.0.1 rebuilt a week later came out as "Update", with no
	// second confirmation - which is what Downgrade exists to ask for.
	installedNewer := Build{Version: "0.0.2", Time: time.Date(2026, 9, 10, 12, 0, 0, 0, time.UTC)}
	downloadedOlder := Build{Version: "0.0.1", Time: time.Date(2026, 9, 18, 12, 0, 0, 0, time.UTC)}

	if got := Decide(downloads, installed, &installedNewer, downloadedOlder, false); got != Downgrade {
		t.Errorf("got %v, want Downgrade", got)
	}
	// And the other way round is still an update, whatever the clocks
	// say: a 0.0.2 built BEFORE the 0.0.1 it replaces (a rebuild of an
	// old tag) is still a later version.
	if got := Decide(downloads, installed, &downloadedOlder, installedNewer, false); got != Update {
		t.Errorf("got %v, want Update", got)
	}
}

func TestTwoBuildsOfOneVersionAreDecidedByTheirClock(t *testing.T) {
	// The case build times exist for, and the one that keeps
	// "rebuild and reinstall" working during development.
	if got := Decide(downloads, installed, &older, newest, false); got != Update {
		t.Errorf("got %v, want Update", got)
	}
	if got := Decide(downloads, installed, &newest, older, false); got != Downgrade {
		t.Errorf("got %v, want Downgrade", got)
	}
}

func TestTheCommitHashSaysNothingAboutWhichBuildIsNewer(t *testing.T) {
	// A build made twenty minutes later whose commit sorts first: "7" sorts
	// before "a", so the whole string must not be compared before the clock
	// is asked - or the newer build asks "older than the one installed.
	// Replace it anyway?". The fixtures above hide it: +aaa and +bbb sort
	// the same way as their times.
	a073239 := Build{Version: "0.0.1+a073239", Time: time.Date(2026, 9, 24, 17, 31, 5, 0, time.UTC)}
	b7766d6c := Build{Version: "0.0.1+7766d6c", Time: time.Date(2026, 9, 24, 17, 51, 13, 0, time.UTC)}

	if got := Decide(downloads, installed, &a073239, b7766d6c, false); got != Update {
		t.Errorf("the later build over the earlier: got %v, want Update", got)
	}
	if got := Decide(downloads, installed, &b7766d6c, a073239, false); got != Downgrade {
		t.Errorf("the earlier build over the later: got %v, want Downgrade", got)
	}
	if got := compareVersions("0.0.1+7766d6c", "0.0.1+a073239"); got != 0 {
		t.Errorf("two builds of 0.0.1 are the same version, got %d", got)
	}
	if got := compareVersions("0.0.2+0000000", "0.0.1+fffffff"); got != 1 {
		t.Errorf("the version still decides first, got %d", got)
	}
}

func TestSameSourceRebuiltAtANewHeadIsTheSameBuild(t *testing.T) {
	// One source built at two commits: 0.0.1+580d0e6, stamped with the
	// time of the helper's last commit, and 0.0.1+48f4c39 with that same
	// time. Neither may be a Downgrade from the other, asking "older than
	// the one installed. Replace it anyway?" about itself.
	when := time.Date(2026, 10, 10, 19, 23, 46, 0, time.UTC)
	shipped := Build{Version: "0.0.1+580d0e6", Time: when}
	rebuilt := Build{Version: "0.0.1+48f4c39", Time: when}

	for _, c := range []struct {
		name            string
		installed, this Build
		running         bool
		want            Action
	}{
		{"the later HEAD over the earlier", shipped, rebuilt, false, StartInstalled},
		{"the earlier HEAD over the later", rebuilt, shipped, false, StartInstalled},
		{"while the installed copy runs", shipped, rebuilt, true, AlreadyRunning},
	} {
		if got := Decide(downloads, installed, &c.installed, c.this, c.running); got != c.want {
			t.Errorf("%s: got %v, want %v", c.name, got, c.want)
		}
	}

	// One second apart is two builds, decided by the clock as before.
	later := Build{Version: "0.0.1+48f4c39", Time: when.Add(time.Second)}
	if got := Decide(downloads, installed, &shipped, later, false); got != Update {
		t.Errorf("a build one second later: got %v, want Update", got)
	}
	// A later version is still an update at the same time, and with no
	// times at all a different hash is still not the same build.
	if got := Decide(downloads, installed, &shipped, Build{Version: "0.0.2+48f4c39", Time: when}, false); got != Update {
		t.Errorf("0.0.2 at the same time: got %v, want Update", got)
	}
	if got := Decide(downloads, installed, &Build{Version: "0.0.1+580d0e6"}, Build{Version: "0.0.1+48f4c39"}, false); got != Downgrade {
		t.Errorf("no build times: got %v, want Downgrade", got)
	}
}

func TestOnlyAFirstInstallTurnsStartWithWindowsOn(t *testing.T) {
	// Every update used to tick it again.
	for action, want := range map[Action]bool{
		Install: true, Update: false, Downgrade: false,
		Run: false, StartInstalled: false, AlreadyRunning: false,
	} {
		if got := SetsStartup(action); got != want {
			t.Errorf("%v: got %v, want %v", action, got, want)
		}
	}
}

func TestDecideFallsBackToVersionsWithoutBuildTimes(t *testing.T) {
	old := Build{Version: "0.0.1+aaa"}
	next := Build{Version: "0.0.2+bbb"}
	if got := Decide(downloads, installed, &old, next, false); got != Update {
		t.Errorf("%v", got)
	}
	if got := Decide(downloads, installed, &next, old, false); got != Downgrade {
		t.Errorf("%v", got)
	}
}

func TestWhatWasInstalledIsRemembered(t *testing.T) {
	dir := t.TempDir()
	if got := ReadInstalled(dir); got != nil {
		t.Fatal("nothing is installed yet")
	}
	if err := WriteInstalled(dir, newest); err != nil {
		t.Fatal(err)
	}
	got := ReadInstalled(dir)
	if got == nil || got.Version != newest.Version || !got.Time.Equal(newest.Time) {
		t.Fatalf("%+v", got)
	}
	if err := ForgetInstalled(dir); err != nil {
		t.Fatal(err)
	}
	if got := ReadInstalled(dir); got != nil {
		t.Fatal("uninstalling forgets it")
	}
	if err := ForgetInstalled(dir); err != nil {
		t.Error("forgetting twice is not an error")
	}
}

// The Programs folder deleted by hand, with installed.json still in
// AppData. The same build used to decide "start the installed copy",
// which was not there, every time it was run.
func TestDecideWithNoProgramOnDiskIsAnInstall(t *testing.T) {
	data, programs := t.TempDir(), t.TempDir()
	program := filepath.Join(programs, "OmniChest 3D Helper", "OmniChest3D-Helper.exe")
	if err := WriteInstalled(data, newest); err != nil {
		t.Fatal(err)
	}

	if got := Installed(data, program); got != nil {
		t.Fatalf("a record without its program is nothing installed: %+v", got)
	}
	if got := Decide(downloads, installed, Installed(data, program), newest, false); got != Install {
		t.Errorf("the same build with its program gone: got %v, want Install", got)
	}

	if err := os.MkdirAll(filepath.Dir(program), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(program, []byte("MZ"), 0o755); err != nil {
		t.Fatal(err)
	}
	if got := Decide(downloads, installed, Installed(data, program), newest, false); got != StartInstalled {
		t.Errorf("the same build with its program there: got %v, want StartInstalled", got)
	}
	if got := Decide(downloads, installed, Installed(data, program), newest, true); got != AlreadyRunning {
		t.Errorf("the same build while it runs: got %v, want AlreadyRunning", got)
	}
}

func TestCopyProgramCopiesTheBytes(t *testing.T) {
	dir := t.TempDir()
	src := filepath.Join(dir, "downloaded.exe")
	dst := filepath.Join(dir, "install", "OmniChest3D-Helper.exe")
	if err := os.WriteFile(src, []byte("MZ program"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := CopyProgram(src, dst); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(dst)
	if err != nil || string(data) != "MZ program" {
		t.Fatalf("%q %v", data, err)
	}

	// An update over the installed copy.
	if err := os.WriteFile(src, []byte("MZ newer"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := CopyProgram(src, dst); err != nil {
		t.Fatal(err)
	}
	data, _ = os.ReadFile(dst)
	if string(data) != "MZ newer" {
		t.Fatalf("%q", data)
	}
}

func TestCleanUpOldCopies(t *testing.T) {
	dir := t.TempDir()
	stale := filepath.Join(dir, "OmniChest3D-Helper.exe.old")
	if err := os.WriteFile(stale, []byte("old"), 0o755); err != nil {
		t.Fatal(err)
	}
	CleanUpOldCopies(dir)
	if _, err := os.Stat(stale); !os.IsNotExist(err) {
		t.Fatal("what an update moved aside should go at the next start")
	}
}

func TestOnlyTheInstallFolderCanBeRemoved(t *testing.T) {
	// -remove-folder is how the temporary copy deletes the install folder
	// after the tray has exited, and it must not take whatever folder it
	// is given: a hidden recursive-delete switch in a program sitting in
	// every user's Programs folder.
	const installed = `C:\Users\someone\AppData\Local\Programs\OmniChest 3D`
	for _, dir := range []string{
		`C:\Users\someone\Documents`,
		`C:\Users\someone\AppData\Local\Programs`,
		`C:\Users\someone\AppData\Local\Programs\OmniChest 3D\..\..\..`,
		`\\tower\stl_out`,
		"",
	} {
		if MayRemove(dir, installed) {
			t.Errorf("%q should not be deletable", dir)
		}
	}
	for _, dir := range []string{
		installed,
		`c:\users\someone\appdata\local\programs\omnichest 3d`,
		installed + `\`,
	} {
		if !MayRemove(dir, installed) {
			t.Errorf("%q is the install folder and must still be removable", dir)
		}
	}
	if MayRemove(installed, "") {
		t.Error("with no install folder known, nothing may be removed")
	}
}

// TestNewerIsTheRuleDecideUses: exported for the tray's "Update
// available", the same rule as Decide's.
func TestNewerIsTheRuleDecideUses(t *testing.T) {
	at := func(day int) time.Time { return time.Date(2026, 11, day, 8, 0, 0, 0, time.UTC) }
	for _, c := range []struct {
		a, b  Build
		newer bool
	}{
		{Build{"0.1.3+x", time.Time{}}, Build{"0.1.1+y", at(25)}, true},
		{Build{"0.1.1+x", at(25)}, Build{"0.1.1+y", at(24)}, true},
		{Build{"0.1.1+x", at(24)}, Build{"0.1.1+y", at(24)}, false},
		{Build{"0.1.1+x", at(23)}, Build{"0.1.1+y", at(24)}, false},
		{Build{"0.1.1+x", at(25)}, Build{"0.1.1+y", time.Time{}}, false},
	} {
		if got := Newer(c.a, c.b); got != c.newer {
			t.Errorf("Newer(%v, %v) = %v", c.a, c.b, got)
		}
	}
}
