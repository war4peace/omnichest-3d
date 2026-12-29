package macdesk

import (
	"archive/zip"
	"bytes"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// zipEntry is one line of a zip the tests make: a folder when its name ends
// in a slash.
type zipEntry struct {
	name string
	mode fs.FileMode
	data string
}

// theBuildsZip is the app as build-mac-app.sh zips it (the served
// 0.1.4+b677bbb, zipinfo): its folders, then its four files, the program
// alone allowed to run.
var theBuildsZip = []zipEntry{
	{name: "OmniChest 3D Helper.app/", mode: fs.ModeDir | 0o755},
	{name: "OmniChest 3D Helper.app/Contents/", mode: fs.ModeDir | 0o755},
	{name: "OmniChest 3D Helper.app/Contents/_CodeSignature/", mode: fs.ModeDir | 0o755},
	{name: "OmniChest 3D Helper.app/Contents/_CodeSignature/CodeResources", mode: 0o644, data: "<plist/>"},
	{name: "OmniChest 3D Helper.app/Contents/MacOS/", mode: fs.ModeDir | 0o755},
	{name: "OmniChest 3D Helper.app/Contents/MacOS/OmniChest 3D Helper", mode: 0o755, data: "\xcf\xfa\xed\xfe program"},
	{name: "OmniChest 3D Helper.app/Contents/Resources/", mode: fs.ModeDir | 0o755},
	{name: "OmniChest 3D Helper.app/Contents/Resources/AppIcon.icns", mode: 0o644, data: "icns"},
	{name: "OmniChest 3D Helper.app/Contents/Info.plist", mode: 0o644, data: "<plist/>"},
}

func makeZip(t *testing.T, entries []zipEntry) string {
	t.Helper()
	var buf bytes.Buffer
	w := zip.NewWriter(&buf)
	for _, e := range entries {
		header := &zip.FileHeader{Name: e.name, Method: zip.Deflate}
		header.SetMode(e.mode)
		if e.mode.IsDir() {
			header.Method = zip.Store
		}
		f, err := w.CreateHeader(header)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := f.Write([]byte(e.data)); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "update.download")
	if err := os.WriteFile(path, buf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// TestAFetchedUpdateIsUnpackedAsTheBuildZippedIt: every file with its
// bytes, the program allowed to run and nothing else, into a folder
// emptied first.
func TestAFetchedUpdateIsUnpackedAsTheBuildZippedIt(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "update")
	if err := os.MkdirAll(filepath.Join(dir, BundleName, "Contents", "Stale"), 0o755); err != nil {
		t.Fatal(err)
	}
	app, err := unpackApp(makeZip(t, theBuildsZip), dir)
	if err != nil {
		t.Fatal(err)
	}
	if app != filepath.Join(dir, BundleName) {
		t.Errorf("unpacked at %s", app)
	}
	for _, e := range theBuildsZip {
		path := filepath.Join(dir, filepath.FromSlash(strings.TrimSuffix(e.name, "/")))
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if e.mode.IsDir() {
			if !info.IsDir() {
				t.Errorf("%s is not a folder", e.name)
			}
			continue
		}
		data, _ := os.ReadFile(path)
		if string(data) != e.data || info.Mode().Perm() != e.mode.Perm() {
			t.Errorf("%s: %q %v", e.name, data, info.Mode())
		}
	}
	if _, err := os.Stat(filepath.Join(app, "Contents", "Stale")); err == nil {
		t.Error("what an earlier update left was kept")
	}
	if !isFetchedIn(dir, ProgramIn(app)) {
		t.Error("the unpacked app is not the fetched update")
	}
}

// TestOnlyTheHelpersAppIsEverUnpacked: a name leaving the app, another
// app, a link, a zip with no program, more than an app ever is, or no zip
// at all, is refused before anything could start.
func TestOnlyTheHelpersAppIsEverUnpacked(t *testing.T) {
	with := func(extra ...zipEntry) []zipEntry { return append(append([]zipEntry{}, theBuildsZip...), extra...) }
	cases := map[string][]zipEntry{
		"a name leaving it":  with(zipEntry{name: "OmniChest 3D Helper.app/../../evil", mode: 0o755, data: "x"}),
		"another app":        with(zipEntry{name: "Other.app/Contents/MacOS/Other", mode: 0o755, data: "x"}),
		"a file beside it":   with(zipEntry{name: "README", mode: 0o644, data: "x"}),
		"an absolute name":   with(zipEntry{name: "/tmp/evil", mode: 0o644, data: "x"}),
		"a link":             with(zipEntry{name: "OmniChest 3D Helper.app/Contents/link", mode: fs.ModeSymlink | 0o777, data: "/etc"}),
		"no program":         theBuildsZip[:5],
		"a program not run":  append(append([]zipEntry{}, theBuildsZip[:5]...), zipEntry{name: theBuildsZip[5].name, mode: 0o644, data: "x"}),
		"a name like it":     {{name: "OmniChest 3D Helper.appx/Contents/MacOS/OmniChest 3D Helper", mode: 0o755, data: "x"}},
		"its name, a folder": {{name: "OmniChest 3D Helper.app", mode: 0o644, data: "x"}},
	}
	for name, entries := range cases {
		dir := filepath.Join(t.TempDir(), "update")
		if app, err := unpackApp(makeZip(t, entries), dir); err == nil {
			t.Errorf("%s: unpacked %s", name, app)
		}
		if _, err := os.Stat(filepath.Join(filepath.Dir(dir), "evil")); err == nil {
			t.Errorf("%s: wrote outside the folder", name)
		}
	}

	notAZip := filepath.Join(t.TempDir(), "update.download")
	if err := os.WriteFile(notAZip, []byte("<html>a proxy's page</html>"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := unpackApp(notAZip, filepath.Join(t.TempDir(), "update")); err == nil {
		t.Error("a file that is not a zip was unpacked")
	}

	limit := maxUnpacked
	maxUnpacked = 8
	defer func() { maxUnpacked = limit }()
	if _, err := unpackApp(makeZip(t, theBuildsZip), filepath.Join(t.TempDir(), "update")); err == nil ||
		!strings.Contains(err.Error(), "more than") {
		t.Errorf("more than an app ever is: %v", err)
	}
}

// TestOnlyTheCopyUnpackedIsAFetchedUpdate: the copy the running helper
// unpacked and asked about, never one opened from Downloads or the
// installed one.
func TestOnlyTheCopyUnpackedIsAFetchedUpdate(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	if UpdateDir() != filepath.Join(DataDir(), "update") {
		t.Errorf("updates go in %s", UpdateDir())
	}
	if !IsFetchedUpdate(ProgramIn(filepath.Join(UpdateDir(), BundleName))) {
		t.Error("the unpacked update is not one")
	}
	for _, program := range []string{
		InstalledProgram(),
		ProgramIn(filepath.Join(home, "Downloads", BundleName)),
		ProgramIn(filepath.Join(UpdateDir(), "nested", BundleName)),
		filepath.Join(UpdateDir(), BundleName, "Contents", "MacOS", "other"),
		filepath.Join(UpdateDir(), ProgramName),
	} {
		if IsFetchedUpdate(program) {
			t.Errorf("%s is taken for the fetched update", program)
		}
	}
}
