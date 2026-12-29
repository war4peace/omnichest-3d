package config

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"omnichest3d/helper/internal/slicers"
)

// fakeSecrets stands in for DPAPI: reversible, and obviously not the
// plain key, which is all the tests need.
type fakeSecrets struct{ broken bool }

func (f fakeSecrets) Protect(plain []byte) ([]byte, error) {
	if f.broken {
		return nil, errors.New("no")
	}
	out := make([]byte, len(plain))
	for i, b := range plain {
		out[i] = b ^ 0x5a
	}
	return out, nil
}

func (f fakeSecrets) Unprotect(sealed []byte) ([]byte, error) {
	if f.broken {
		return nil, errors.New("this data cannot be unsealed on this computer")
	}
	return f.Protect(sealed)
}

func TestSettingsSurviveARestart(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(filepath.Join(dir, "helper"), fakeSecrets{})
	if err != nil {
		t.Fatal(err)
	}
	if c, err := store.Load(); err != nil || c.Server != "" {
		t.Fatalf("a helper that has not been set up is not an error: %+v %v", c, err)
	}
	want := Config{
		Server: "http://192.0.2.212:9791", KeyServer: "http://192.0.2.212:9791",
		ComputerID: 4, ComputerName: "DESKTOP-PC", Account: "workbench",
		Libraries: []Library{{ServerRoot: "/mnt/nas/stl_lib", Label: "stl_lib", Path: `V:\3DPrinting\Models`, UNC: `\\tower\software\3DPrinting\Models`}},
		Slicers:   slicers.Settings{Disabled: []string{"lychee"}},
	}
	if err := store.Save(want); err != nil {
		t.Fatal(err)
	}
	again, err := Open(store.Dir(), fakeSecrets{})
	if err != nil {
		t.Fatal(err)
	}
	got, err := again.Load()
	if err != nil {
		t.Fatal(err)
	}
	if got.Server != want.Server || got.ComputerName != want.ComputerName || got.Libraries[0].Path != want.Libraries[0].Path {
		t.Fatalf("%+v", got)
	}
	// Which server issued the key is remembered with everything else,
	// because the key is only ever sent back to that one.
	if got.KeyServer != want.KeyServer {
		t.Errorf("the key's own server was not kept: %q", got.KeyServer)
	}
	if got.Libraries[0].Local() != want.Libraries[0].UNC {
		t.Error("opening uses the share form")
	}
	if len(got.Slicers.Disabled) != 1 || got.Slicers.Disabled[0] != "lychee" {
		t.Error("slicer choices are kept")
	}
}

func TestTheKeyIsNeverStoredAsItIs(t *testing.T) {
	dir := t.TempDir()
	store, _ := Open(dir, fakeSecrets{})
	const key = "omnichest_verysecretkey"
	if err := store.SetKey(key); err != nil {
		t.Fatal(err)
	}
	if got := store.Key(); got != key {
		t.Fatalf("%q", got)
	}
	raw, err := os.ReadFile(filepath.Join(dir, "key.bin"))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), key) || strings.Contains(string(raw), "omnichest_") {
		t.Fatal("the key is on disk in plain sight")
	}
	if err := store.ClearKey(); err != nil {
		t.Fatal(err)
	}
	if got := store.Key(); got != "" {
		t.Fatalf("%q", got)
	}
	if err := store.ClearKey(); err != nil {
		t.Error("clearing a key that is already gone is not an error")
	}
}

func TestAKeyThisComputerCannotUnsealCountsAsNoKey(t *testing.T) {
	dir := t.TempDir()
	store, _ := Open(dir, fakeSecrets{})
	_ = store.SetKey("omnichest_key")
	// The same file, on a computer (or after a password reset) where it
	// cannot be unsealed any more.
	broken, _ := Open(dir, fakeSecrets{broken: true})
	if got := broken.Key(); got != "" {
		t.Fatalf("%q - the helper should ask to pair again", got)
	}
}

func TestSettingsAreNeverLeftHalfWritten(t *testing.T) {
	dir := t.TempDir()
	store, _ := Open(dir, fakeSecrets{})
	if err := store.Save(Config{Server: "http://a"}); err != nil {
		t.Fatal(err)
	}
	if err := store.Save(Config{Server: "http://b"}); err != nil {
		t.Fatal(err)
	}
	entries, _ := os.ReadDir(dir)
	for _, entry := range entries {
		if strings.Contains(entry.Name(), ".json.") {
			t.Errorf("a temporary file was left behind: %s", entry.Name())
		}
	}
	data, _ := os.ReadFile(filepath.Join(dir, "config.json"))
	var c Config
	if err := json.Unmarshal(data, &c); err != nil || c.Server != "http://b" {
		t.Fatalf("%s", data)
	}
}

func TestABrokenConfigIsSaidSoRatherThanIgnored(t *testing.T) {
	dir := t.TempDir()
	store, _ := Open(dir, fakeSecrets{})
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte("{not json"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Load(); err == nil {
		t.Fatal("a config that cannot be read is not the same as none")
	}
}

func TestAConfigWrittenBeforeKeyServerExistedStillLoads(t *testing.T) {
	// An upgrade in place: `key_server` is simply absent, which must read
	// as "not recorded" rather than as an error or as a different server.
	// The helper stamps it at the next start.
	dir := t.TempDir()
	store, _ := Open(dir, fakeSecrets{})
	old := `{"server":"http://192.0.2.10:9791","computer_id":3,"slicers":{}}`
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(old), 0o600); err != nil {
		t.Fatal(err)
	}

	got, err := store.Load()

	if err != nil {
		t.Fatal(err)
	}
	if got.Server != "http://192.0.2.10:9791" || got.KeyServer != "" {
		t.Fatalf("%+v", got)
	}
}

func TestAKeyGoesOnlyToTheServerThatIssuedIt(t *testing.T) {
	// Pointing the helper at another address used to POST the key straight
	// to it: a different OmniChest 3D - a dev server, or a typo onto a
	// neighbour's - answers the API's own JSON 401, the helper throws the
	// key away, and going back to the first server then needs a fresh
	// pairing, with the old computer still listed there and never revoked.
	const key = "omnichest_secret"
	cases := []struct {
		name string
		cfg  Config
		want string
	}{
		{"the server that issued it", Config{Server: "http://a:9791", KeyServer: "http://a:9791"}, key},
		{"another server", Config{Server: "http://b:9791", KeyServer: "http://a:9791"}, ""},
		{"not recorded, so it belongs here", Config{Server: "http://a:9791"}, key},
		{"no key at all", Config{Server: "http://a:9791", KeyServer: "http://a:9791"}, ""},
	}
	for _, c := range cases {
		have := key
		if c.name == "no key at all" {
			have = ""
		}
		if got := KeyFor(c.cfg, have); got != c.want {
			t.Errorf("%s: KeyFor(%+v, %q) = %q", c.name, c.cfg, have, got)
		}
	}
}

func TestTheKeyIsRevokedOnTheServerThatIssuedIt(t *testing.T) {
	// The address the helper points at is not the key's server once
	// "Change server address…" has moved it, and only the key's server can
	// take the computer off its list.
	cases := []struct {
		name string
		cfg  Config
		want string
	}{
		{"the server that issued it", Config{Server: "http://b:9791", KeyServer: "http://a:9791"}, "http://a:9791"},
		{"the same address", Config{Server: "http://a:9791", KeyServer: "http://a:9791"}, "http://a:9791"},
		{"not recorded, so it belongs here", Config{Server: "http://a:9791"}, "http://a:9791"},
		{"nowhere", Config{}, ""},
	}
	for _, c := range cases {
		if got := KeyIssuer(c.cfg); got != c.want {
			t.Errorf("%s: KeyIssuer(%+v) = %q, want %q", c.name, c.cfg, got, c.want)
		}
	}
}

func TestOpenedWindowsComeToTheFrontUnlessTheMenuSaysOtherwise(t *testing.T) {
	// A config from before the choice existed has no open_behind at all,
	// and must keep the old behavior.
	dir := t.TempDir()
	store, _ := Open(dir, fakeSecrets{})
	old := `{"server":"http://192.0.2.10:9791","computer_id":3,"slicers":{}}`
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(old), 0o600); err != nil {
		t.Fatal(err)
	}
	got, err := store.Load()
	if err != nil {
		t.Fatal(err)
	}
	if !got.BringsToFront() {
		t.Fatalf("a config without the field brings nothing forward: %+v", got)
	}

	got.OpenBehind = true
	if err := store.Save(got); err != nil {
		t.Fatal(err)
	}
	again, err := store.Load()
	if err != nil {
		t.Fatal(err)
	}
	if again.BringsToFront() {
		t.Fatal("unticking it did not survive a restart")
	}
}

// The one library a helper from before the list kept, under "library", is
// read into the list - as a library already seen - and the old field is
// never written again.
func TestTheOneLibraryOfAnOlderHelperIsReadIntoTheList(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "helper")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	old := `{"server": "http://192.0.2.212:9791", "library": {"server_root": "/mnt/nas/stl_lib",` +
		` "path": "V:\\stl_lib", "unc": "\\\\tower\\stl_lib"}, "slicers": {}}`
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(old), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := Open(dir, fakeSecrets{})
	if err != nil {
		t.Fatal(err)
	}
	got, err := store.Load()
	if err != nil {
		t.Fatal(err)
	}
	l, ok := got.LibraryFor("/mnt/nas/stl_lib")
	if !ok || l.Path != `V:\stl_lib` || l.Local() != `\\tower\stl_lib` || got.Legacy != nil {
		t.Fatalf("%+v", got)
	}
	if !got.HasSeen("/mnt/nas/stl_lib") {
		t.Error("the library it had is not news")
	}
	got.SetLibrary(Library{ServerRoot: "/mnt/models", Label: "Models", Path: `M:\`})
	if err := store.Save(got); err != nil {
		t.Fatal(err)
	}
	written, err := os.ReadFile(filepath.Join(dir, "config.json"))
	if err != nil {
		t.Fatal(err)
	}
	var raw map[string]any
	if err := json.Unmarshal(written, &raw); err != nil {
		t.Fatal(err)
	}
	if _, there := raw["library"]; there {
		t.Error("the old field is written again", string(written))
	}
	if list, _ := raw["libraries"].([]any); len(list) != 2 {
		t.Error("both libraries are kept", string(written))
	}
}

func TestALibraryIsKeptOncePerServerRoot(t *testing.T) {
	var c Config
	c.SetLibrary(Library{ServerRoot: "/a", Path: `A:\`})
	c.SetLibrary(Library{ServerRoot: "/b", Path: `B:\`})
	c.SetLibrary(Library{ServerRoot: "/a", Path: `C:\`})
	if len(c.Libraries) != 2 || c.Libraries[0].Path != `C:\` || c.Libraries[1].Path != `B:\` {
		t.Fatalf("%+v", c.Libraries)
	}
	if _, ok := c.LibraryFor("/c"); ok {
		t.Error("no folder for a library never chosen")
	}
	if len(c.Mapped()) != 2 || !c.HasSeen("/a") || !c.HasSeen("/b") || c.HasSeen("/c") {
		t.Errorf("%+v", c)
	}
}

// A print folder's place here is kept apart from the libraries', once per
// folder of the server's, and is there after a restart.
func TestAPrintFolderIsKeptOncePerServerRoot(t *testing.T) {
	store, err := Open(t.TempDir(), fakeSecrets{})
	if err != nil {
		t.Fatal(err)
	}
	c, _ := store.Load()
	c.SetPrints(Library{ServerRoot: "/a", Path: `A:\`})
	c.SetPrints(Library{ServerRoot: "/b", Path: `B:\`})
	c.SetPrints(Library{ServerRoot: "/a", Path: `C:\`})
	if err := store.Save(c); err != nil {
		t.Fatal(err)
	}
	c, err = store.Load()
	if err != nil || len(c.Prints) != 2 || len(c.Libraries) != 0 || len(c.Mapped()) != 0 {
		t.Fatalf("%+v, %v", c, err)
	}
	if l, ok := c.PrintsFor("/a"); !ok || l.Path != `C:\` {
		t.Errorf("%+v", l)
	}
	for _, root := range []string{"", "/c"} {
		if l, ok := c.PrintsFor(root); ok {
			t.Errorf("a folder for %q: %+v", root, l)
		}
	}
}

// Folders is what a Mac opens the shares of as the helper starts: every
// folder kept, of any kind, and none that is unset.
func TestFoldersAreTheLibrariesTheDownloadsAndThePrints(t *testing.T) {
	var c Config
	if folders := c.Folders(); len(folders) != 0 {
		t.Errorf("%q", folders)
	}
	c.SetLibrary(Library{ServerRoot: "/a", Path: "/Volumes/a"})
	c.SetLibrary(Library{ServerRoot: "/unset"})
	c.SetPrints(Library{ServerRoot: "/p", Path: "/Volumes/p"})
	c.SetPrints(Library{ServerRoot: "/unset"})
	c.Downloads = &Library{ServerRoot: "/d", Path: "/Volumes/d"}
	if got := strings.Join(c.Folders(), "|"); got != "/Volumes/a|/Volumes/p|/Volumes/d" {
		t.Errorf("%q", got)
	}
	c.Downloads = &Library{ServerRoot: "/d"}
	if got := c.Folders(); len(got) != 2 {
		t.Errorf("%q", got)
	}
}
