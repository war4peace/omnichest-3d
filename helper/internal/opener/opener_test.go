package opener

import (
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
	"unicode"

	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

type launch struct {
	program string
	args    []string
	dir     string
}

type activation struct {
	appID string
	args  []string
}

type fakes struct {
	launched  []launch
	activated []activation
	sandboxed []sandboxed
	explored  []string
	shown     []string
	documents []string
	fail      error
	files     map[string]bool // lower-case path -> is a regular file; false is a folder
	notes     []string
	//: Whether ANSISafe behaves like a machine whose code page best-fits :
	//fullwidth punctuation onto ASCII - every Windows machine with a :
	//single-byte code page.
	bestFit bool
}

func (f *fakes) Launch(program string, args []string, dir string) error {
	if f.fail != nil {
		return f.fail
	}
	f.launched = append(f.launched, launch{program, args, dir})
	return nil
}

type sandboxed struct {
	slicer string
	args   []string
	files  []string
}

func (f *fakes) StartSandboxed(slicer slicers.Slicer, args, files []string) error {
	if f.fail != nil {
		return f.fail
	}
	f.sandboxed = append(f.sandboxed, sandboxed{slicer.ID, args, files})
	return nil
}

// IsProgram is Windows' rule, in which these tests are written.
func (f *fakes) IsProgram(path string) bool { return slicers.Runnable(path) }

func (f *fakes) Activate(appID string, args []string) error {
	if f.fail != nil {
		return f.fail
	}
	f.activated = append(f.activated, activation{appID, args})
	return nil
}

func (f *fakes) OpenFolder(path string) error {
	if f.fail != nil {
		return f.fail
	}
	f.explored = append(f.explored, path)
	return nil
}

func (f *fakes) ShowFile(path string) error {
	if f.fail != nil {
		return f.fail
	}
	f.shown = append(f.shown, path)
	return nil
}

func (f *fakes) OpenDocument(path string) error {
	if f.fail != nil {
		return f.fail
	}
	f.documents = append(f.documents, path)
	return nil
}

func (f *fakes) FullPath(path string) (string, error) { return path, nil }

// ansiMap stands in for Windows' best-fit conversion: each rune here
// becomes the byte it maps to on a single-byte code page, everything
// else is left alone. U+FF02 -> `"` is the real cp1252 mapping, and the
// one that ends the helper's quoting early.
var ansiMap = map[rune]rune{'\uff02': '"', '\uff3c': '\\', '\uff0f': '/'}

func (f *fakes) ANSISafe(path string) bool {
	if !f.bestFit {
		return true
	}
	converted := strings.Map(func(r rune) rune {
		if mapped, ok := ansiMap[r]; ok {
			return mapped
		}
		return r
	}, path)
	return winpath.ANSIMatches(path, converted)
}

func (f *fakes) IsRegularFile(path string) (bool, error) {
	regular, known := f.files[strings.ToLower(path)]
	if !known {
		return false, errors.New("the system cannot find the file specified")
	}
	return regular, nil
}

func (f *fakes) IsDirectory(path string) (bool, error) {
	regular, known := f.files[strings.ToLower(path)]
	if !known {
		return false, errors.New("the system cannot find the path specified")
	}
	return !regular, nil
}

func (f *fakes) Notify(title, text string) { f.notes = append(f.notes, text) }

const libraryRoot = "/mnt/nas/stl_lib"

func newOpener(f *fakes) *Opener {
	list := []slicers.Slicer{
		{ID: "prusaslicer", Name: "PrusaSlicer", Program: `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe`,
			Args: []string{"--single-instance"}, Formats: []string{"stl", "3mf"}, Enabled: true},
		{ID: "chitubox", Name: "CHITUBOX", Program: `C:\Program Files\CHITUBOX  V1.9.5\CHITUBOX.exe`,
			Formats: []string{"stl"}, Enabled: true},
		{ID: "lychee", Name: "Lychee Slicer", Program: `C:\Program Files\LycheeSlicer\LycheeSlicer.exe`,
			Formats: []string{"stl"}, Enabled: false},
		{ID: "cura", Name: "UltiMaker Cura", Program: "", Formats: []string{"stl"}, Enabled: true},
		// A Store install.
		{ID: "orcaslicer", Name: "OrcaSlicer", Version: "2.4.3.0",
			Program: `C:\Program Files\WindowsApps\OrcaSlicer.OrcaSlicer_2.4.3.0_x64__3qd7h69xpne0g\orca-slicer.exe`,
			AppID:   orcaAppID, Formats: []string{"stl", "3mf"}, Enabled: true},
	}
	return &Opener{
		Slicers:   func() []slicers.Slicer { return list },
		Libraries: func() []Library { return []Library{{ServerRoot: libraryRoot, Local: `\\tower\stl_lib`}} },
		Files:     f,
		Launcher:  f,
		Notifier:  f,
	}
}

func openRequest(path ...string) protocol.Request {
	if len(path) == 0 {
		path = []string{"Anime", "Base 2.stl"}
	}
	return protocol.Request{
		ID: "r1", Kind: protocol.KindOpen, Slicer: "prusaslicer",
		Model:       &protocol.Model{ID: 7, PackID: 3, Name: path[len(path)-1], Format: "stl", SizeBytes: 10},
		LibraryRoot: libraryRoot, Path: path, RequestedBy: "workbench",
	}
}

func TestAModelIsOpenedInItsSlicer(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	result := newOpener(f).Handle(openRequest())
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 1 {
		t.Fatalf("%+v", f.launched)
	}
	got := f.launched[0]
	if got.program != `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe` {
		t.Error(got.program)
	}
	if len(got.args) != 2 || got.args[0] != "--single-instance" || got.args[1] != `\\tower\stl_lib\Anime\Base 2.stl` {
		t.Errorf("%q", got.args)
	}
	if got.dir != `C:\Program Files\Prusa3D\PrusaSlicer` {
		t.Error(got.dir)
	}
	if len(f.notes) != 1 || !strings.Contains(f.notes[0], "Base 2.stl") {
		t.Errorf("%q", f.notes)
	}
}

const orcaAppID = "OrcaSlicer.OrcaSlicer_3qd7h69xpne0g!OrcaSlicer"

func orcaRequest(path ...string) protocol.Request {
	req := openRequest(path...)
	req.Slicer = "orcaslicer"
	return req
}

func TestAStoreSlicerIsStartedByWindowsNotRunFromItsFolder(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	result := newOpener(f).Handle(orcaRequest())
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 0 {
		t.Fatalf("a packaged program must never be run by its path: %+v", f.launched)
	}
	if len(f.activated) != 1 {
		t.Fatalf("%+v", f.activated)
	}
	got := f.activated[0]
	if got.appID != orcaAppID {
		t.Error(got.appID)
	}
	// The path and nothing else: OrcaSlicer rejects --single-instance and
	// would not open at all.
	if len(got.args) != 1 || got.args[0] != `\\tower\stl_lib\Anime\Base 2.stl` {
		t.Errorf("%q", got.args)
	}
}

func TestAStoreSlicerGetsEveryCheckFirst(t *testing.T) {
	cases := []struct {
		name string
		req  protocol.Request
		code string
	}{
		{"missing file", orcaRequest("Anime", "Gone.stl"), protocol.ErrNotFound},
		{"climbs out", orcaRequest("..", "secret.stl"), protocol.ErrOther},
		{"wrong format", func() protocol.Request { r := orcaRequest("Anime", "Boat.lys"); r.Model.Format = "lys"; return r }(),
			protocol.ErrUnsupportedFormat},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\boat.lys`: true}}
			result := newOpener(f).Handle(c.req)
			if result.OK || result.Error != c.code {
				t.Fatalf("want %s, got %+v", c.code, result)
			}
			if len(f.activated)+len(f.launched) != 0 {
				t.Errorf("nothing may start after a refusal: %+v %+v", f.activated, f.launched)
			}
		})
	}
}

func TestAStoreSlicerThatWillNotStartSaysWhy(t *testing.T) {
	f := &fakes{
		files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true},
		fail:  errors.New("the app could not be activated: 0x80270254"),
	}
	result := newOpener(f).Handle(orcaRequest())
	if result.OK || result.Error != protocol.ErrLaunchFailed || !strings.Contains(result.Detail, "0x80270254") {
		t.Fatalf("%+v", result)
	}
}

func TestTheFileMustBeThere(t *testing.T) {
	f := &fakes{files: map[string]bool{}}
	result := newOpener(f).Handle(openRequest())
	if result.OK || result.Error != protocol.ErrNotFound {
		t.Fatalf("%+v", result)
	}
	if !strings.Contains(result.Detail, `\\tower\stl_lib\Anime\Base 2.stl`) {
		t.Errorf("the path the helper looked for belongs in the answer: %q", result.Detail)
	}
	if len(f.launched) != 0 {
		t.Error("nothing should have been started")
	}
}

func TestAFolderIsNotAModel(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: false}}
	if result := newOpener(f).Handle(openRequest()); result.Error != protocol.ErrNotFound {
		t.Fatalf("%+v", result)
	}
}

func TestOnlyASlicerThisComputerHasAndUses(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	o := newOpener(f)
	for _, id := range []string{"bambustudio", "lychee", "cura", ""} {
		req := openRequest()
		req.Slicer = id
		result := o.Handle(req)
		if result.OK || result.Error != protocol.ErrUnknownSlicer {
			t.Errorf("%s: %+v", id, result)
		}
	}
	if len(f.launched) != 0 {
		t.Error("nothing should have been started")
	}
}

func TestTheFormatMustSuitTheSlicerAndTheFile(t *testing.T) {
	f := &fakes{files: map[string]bool{
		`\\tower\stl_lib\anime\base 2.stl`:      true,
		`\\tower\stl_lib\anime\panel.3mf`:       true,
		`\\tower\stl_lib\anime\prusaslicer.ini`: true,
	}}
	o := newOpener(f)

	req := openRequest("Anime", "Panel.3mf")
	req.Slicer, req.Model.Format = "chitubox", "3mf"
	if result := o.Handle(req); result.Error != protocol.ErrUnsupportedFormat {
		t.Errorf("CHITUBOX opens no 3MF: %+v", result)
	}

	// A settings file dressed up as a model must not reach PrusaSlicer,
	// which would load it as its configuration.
	req = openRequest("Anime", "PrusaSlicer.ini")
	req.Model.Format = "stl"
	result := o.Handle(req)
	if result.Error != protocol.ErrUnsupportedFormat || !strings.Contains(result.Detail, ".ini") {
		t.Errorf("%+v", result)
	}
	if len(f.launched) != 0 {
		t.Error("nothing should have been started")
	}
}

func TestTheLibraryMustBeTheOneThisHelperKnows(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	o := newOpener(f)

	req := openRequest()
	req.LibraryRoot = "/mnt/nas/somewhere-else"
	if result := o.Handle(req); result.Error != protocol.ErrNotMapped {
		t.Errorf("%+v", result)
	}

	o.Libraries = func() []Library { return nil }
	if result := o.Handle(openRequest()); result.Error != protocol.ErrNotMapped {
		t.Errorf("%+v", result)
	}
}

// A request names its pack's library, and is opened under this computer's
// folder for THAT library.
func TestEachRequestIsOpenedUnderItsOwnLibrarysFolder(t *testing.T) {
	f := &fakes{files: map[string]bool{
		`\\tower\stl_lib\anime\base 2.stl`: true,
		`m:\models\fantasy\dragon.stl`:     true,
	}}
	o := newOpener(f)
	o.Libraries = func() []Library {
		return []Library{
			{ServerRoot: libraryRoot, Local: `\\tower\stl_lib`},
			{ServerRoot: "/mnt/models", Local: `M:\Models`},
		}
	}

	if result := o.Handle(openRequest()); !result.OK {
		t.Fatalf("the first library: %+v", result)
	}
	req := openRequest("Fantasy", "Dragon.stl")
	req.LibraryRoot = "/mnt/models"
	if result := o.Handle(req); !result.OK {
		t.Fatalf("the second library: %+v", result)
	}
	if len(f.launched) != 2 || !strings.HasSuffix(f.launched[1].args[len(f.launched[1].args)-1], `M:\Models\Fantasy\Dragon.stl`) {
		t.Fatalf("%+v", f.launched)
	}

	req.LibraryRoot = "/mnt/curated"
	result := o.Handle(req)
	if result.Error != protocol.ErrNotMapped || !strings.Contains(result.Detail, "/mnt/curated") {
		t.Errorf("a library with no folder here is named: %+v", result)
	}
}

func TestPathsThatCouldLeaveTheFolderAreRefused(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	o := newOpener(f)
	for _, path := range [][]string{
		{"..", "..", "Windows", "System32", "calc.exe"},
		{`Anime\..\..\etc`, "Base 2.stl"},
		{"Anime", "Base 2.stl:stream"},
		{"", "Base 2.stl"},
		{"Anime", "CON"},
		{"Anime", "Base 2.stl "},
		{},
	} {
		req := openRequest()
		req.Path = path
		if len(path) > 0 {
			req.Model.Format = "stl"
		}
		result := o.Handle(req)
		if result.OK || (result.Error != protocol.ErrOther && result.Error != protocol.ErrUnsupportedFormat) {
			t.Errorf("%q: %+v", path, result)
		}
	}
	if len(f.launched) != 0 {
		t.Error("nothing should have been started")
	}
}

func TestANameWindowsCannotStoreIsReportedAsMissing(t *testing.T) {
	f := &fakes{files: map[string]bool{}}
	req := openRequest("Anime", "what?.stl")
	result := newOpener(f).Handle(req)
	if result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, "?") {
		t.Fatalf("%+v", result)
	}
}

func TestAResolvedPathOutsideTheFolderIsRefused(t *testing.T) {
	f := &fakes{files: map[string]bool{`c:\windows\system32\calc.exe`: true}}
	o := newOpener(f)
	o.Files = trickyFiles{f}
	if result := o.Handle(openRequest()); result.Error != protocol.ErrOther {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 0 {
		t.Error("nothing should have been started")
	}
}

// trickyFiles stands in for a Windows path rule the checks did not know
// about: whatever was asked for, the resolved path is somewhere else.
type trickyFiles struct{ *fakes }

func (trickyFiles) FullPath(string) (string, error) { return `C:\Windows\System32\calc.exe`, nil }

func TestAFailedLaunchIsReported(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}, fail: errors.New("access is denied")}
	result := newOpener(f).Handle(openRequest())
	if result.Error != protocol.ErrLaunchFailed || !strings.Contains(result.Detail, "access is denied") {
		t.Fatalf("%+v", result)
	}
}

func TestTooManyOpensInAMinuteAreRefused(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	o := newOpener(f)
	now := time.Now()
	o.Now = func() time.Time { return now }
	o.MaxPerMinute = 3
	for i := 0; i < 3; i++ {
		if result := o.Handle(openRequest()); !result.OK {
			t.Fatalf("%d: %+v", i, result)
		}
	}
	if result := o.Handle(openRequest()); result.OK || !strings.Contains(result.Detail, "minute") {
		t.Fatalf("%+v", result)
	}
	now = now.Add(61 * time.Second)
	if result := o.Handle(openRequest()); !result.OK {
		t.Fatalf("the cap is for a minute, not for ever: %+v", result)
	}
}

func TestIdentifyOnlyShowsAMessage(t *testing.T) {
	f := &fakes{files: map[string]bool{}}
	result := newOpener(f).Handle(protocol.Request{
		ID: "r2", Kind: protocol.KindIdentify, RequestedBy: "workbench", BrowserAddress: "192.0.2.90",
	})
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.notes) != 1 || !strings.Contains(f.notes[0], "workbench") || !strings.Contains(f.notes[0], "192.0.2.90") {
		t.Errorf("%q", f.notes)
	}
	if len(f.launched) != 0 {
		t.Error("identify starts nothing")
	}
}

// A NUL decoded from the server's JSON reached the balloon, where
// Windows' string conversion panicked inside the tray's window
// procedure; a 5,000-character name reached it unclipped. Decoded from
// real JSON, the way the relay hands requests over.
func TestIdentifyShowsNoControlCharacterAndNothingUnclipped(t *testing.T) {
	var req protocol.Request
	body := `{"id":"r4","kind":"identify","requested_by":"eve\u0000x\nnext","browser_address":"203.0.113.9\u0000"}`
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatal(err)
	}
	f := &fakes{files: map[string]bool{}}
	if result := newOpener(f).Handle(req); !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.notes) != 1 {
		t.Fatalf("%q", f.notes)
	}
	for _, r := range f.notes[0] {
		if unicode.IsControl(r) {
			t.Fatalf("the balloon carries a control character: %q", f.notes[0])
		}
	}
	if !strings.Contains(f.notes[0], "eve x next") || !strings.Contains(f.notes[0], "(203.0.113.9)") {
		t.Errorf("%q", f.notes[0])
	}

	req.RequestedBy = strings.Repeat("a", 5000)
	f.notes = nil
	newOpener(f).Handle(req)
	if n := len([]rune(f.notes[0])); n > 150 {
		t.Errorf("a 5,000-character name made a %d-character balloon", n)
	}
}

func TestAKindThisHelperDoesNotKnow(t *testing.T) {
	f := &fakes{files: map[string]bool{}}
	result := newOpener(f).Handle(protocol.Request{ID: "r3", Kind: "teleport"})
	if result.OK || result.Error != protocol.ErrUnsupported {
		t.Fatalf("%+v", result)
	}
}

func TestASlicerThatIsNotAProgramIsRefused(t *testing.T) {
	// "Add a slicer…" filters the file dialog for *.exe and a typed name
	// walks past it. Unless the extension is looked at, a .cmd or .bat is
	// started by the command interpreter with the model's name on its
	// command line, parsed again by rules the helper's quoting knows
	// nothing about.
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	o := newOpener(f)
	o.Slicers = func() []slicers.Slicer {
		return []slicers.Slicer{{
			ID: "custom-batch", Name: "My Slicer", Program: `C:\tools\slice.cmd`,
			Formats: []string{"stl"}, Enabled: true, Custom: true,
		}}
	}
	req := openRequest()
	req.Slicer = "custom-batch"

	result := o.Handle(req)

	if result.OK || result.Error != protocol.ErrLaunchFailed {
		t.Fatalf("%+v", result)
	}
	if !strings.Contains(result.Detail, "slice.cmd") || !strings.Contains(result.Detail, ".exe") {
		t.Errorf("the reason should name the file and what was wanted: %q", result.Detail)
	}
	if len(f.launched) != 0 {
		t.Fatalf("it was started anyway: %+v", f.launched)
	}
}

func TestAFullwidthQuoteIsRefusedOnAnANSIMachine(t *testing.T) {
	// winpath.CheckSegment refuses `"` and not U+FF02 FULLWIDTH QUOTATION
	// MARK, which is legal on NTFS, on SMB and on the Linux server.
	// os/exec and cmdline.Join quote correctly for anything reading
	// GetCommandLineW - every slicer tested here - but a C runtime that
	// builds argv from GetCommandLineA sees Windows' best-fit conversion,
	// where U+FF02 becomes a real quote and the helper's quoting ends
	// early. Parsed by CommandLineToArgvW rules, the name below is 2
	// arguments wide and 5 after best fit, with `--load` and an `.ini`
	// among them.
	hostile := "a＂ --load ＼＼tower＼stl_lib＼Pack＼evil.ini ＂b.stl"
	f := &fakes{
		bestFit: true,
		files:   map[string]bool{strings.ToLower(`\\tower\stl_lib\` + hostile): true},
	}

	result := newOpener(f).Handle(openRequest(hostile))

	if result.OK || result.Error != protocol.ErrOther {
		t.Fatalf("%+v", result)
	}
	if !strings.Contains(result.Detail, "cannot be passed safely") {
		t.Errorf("%q", result.Detail)
	}
	if len(f.launched) != 0 {
		t.Fatalf("it was launched anyway: %+v", f.launched)
	}
}

func TestOrdinaryNonASCIINamesStillOpen(t *testing.T) {
	// The check is exact, not a character list: a name is refused only
	// when the conversion INVENTS a quote or a separator. Most of the
	// library is named like this.
	for _, name := range []string{"Drache – groß.stl", "向日葵笔壳.stl", "Ärger (v2).stl"} {
		f := &fakes{
			bestFit: true,
			files:   map[string]bool{strings.ToLower(`\\tower\stl_lib\` + name): true},
		}
		result := newOpener(f).Handle(openRequest(name))
		if !result.OK {
			t.Errorf("%q: %+v", name, result)
		}
	}
}

// --- a pack's folder, in Explorer -------------------------------------

const packFolder = `\\tower\stl_lib\anime\some pack` // as the fakes key it: lower case

func folderRequest(path ...string) protocol.Request {
	if len(path) == 0 {
		path = []string{"Anime", "Some Pack"}
	}
	return protocol.Request{
		ID: "f1", Kind: protocol.KindOpenFolder, Pack: &protocol.Pack{ID: 3, Name: "Some Pack"},
		LibraryRoot: libraryRoot, Path: path, RequestedBy: "workbench",
	}
}

func TestAPackFolderIsShownInExplorer(t *testing.T) {
	f := &fakes{files: map[string]bool{packFolder: false}}
	result := newOpener(f).Handle(folderRequest())
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	// This computer's own folder for the library, joined with the
	// server's segments: the path each machine names the share by.
	if len(f.explored) != 1 || f.explored[0] != `\\tower\stl_lib\Anime\Some Pack` {
		t.Fatalf("%q", f.explored)
	}
	if len(f.launched)+len(f.activated) != 0 {
		t.Fatalf("a folder request started a program: %+v %+v", f.launched, f.activated)
	}
	if len(f.notes) != 1 || f.notes[0] != "Opening Some Pack in Explorer." {
		t.Fatalf("%q", f.notes)
	}
}

func TestAFolderRequestMustFindAFolder(t *testing.T) {
	for name, files := range map[string]map[string]bool{
		"a file where the folder should be": {packFolder: true},
		"nothing there at all":              {},
	} {
		f := &fakes{files: files}
		result := newOpener(f).Handle(folderRequest())
		if result.OK || result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, `Some Pack`) {
			t.Errorf("%s: %+v", name, result)
		}
		if len(f.explored) != 0 {
			t.Errorf("%s: explored %q", name, f.explored)
		}
	}
}

func TestAFolderIsHeldToTheSameChecksAsAFile(t *testing.T) {
	cases := []struct {
		name    string
		request protocol.Request
		code    string
	}{
		{"no pack", protocol.Request{ID: "f2", Kind: protocol.KindOpenFolder, LibraryRoot: libraryRoot,
			Path: []string{"Anime", "Some Pack"}}, protocol.ErrOther},
		{"no path", protocol.Request{ID: "f3", Kind: protocol.KindOpenFolder, Pack: &protocol.Pack{ID: 3},
			LibraryRoot: libraryRoot, Path: []string{}}, protocol.ErrOther},
		{"a step out", folderRequest("Anime", ".."), protocol.ErrOther},
		{"a name Windows cannot have", folderRequest("Anime", "What?"), protocol.ErrNotFound},
		// The two reference-library packs whose names end in a space
		// land here, as a model named that way does.
		{"a trailing space", folderRequest("_UNSORTED", "Terrain "), protocol.ErrOther},
		{"a device name", folderRequest("Anime", "CON"), protocol.ErrOther},
	}
	for _, c := range cases {
		f := &fakes{files: map[string]bool{packFolder: false}}
		if c.request.Path == nil {
			c.request.Path = []string{}
		}
		result := newOpener(f).Handle(c.request)
		if result.OK || result.Error != c.code {
			t.Errorf("%s: %+v", c.name, result)
		}
		if len(f.explored) != 0 {
			t.Errorf("%s: explored %q", c.name, f.explored)
		}
	}

	other := folderRequest()
	other.LibraryRoot = "/mnt/nas/somewhere_else"
	f := &fakes{files: map[string]bool{packFolder: false}}
	if result := newOpener(f).Handle(other); result.OK || result.Error != protocol.ErrNotMapped {
		t.Errorf("another library: %+v", result)
	}
	o := newOpener(f)
	o.Libraries = func() []Library { return nil }
	if result := o.Handle(folderRequest()); result.OK || result.Error != protocol.ErrNotMapped {
		t.Errorf("no folder set: %+v", result)
	}
}

func TestAFolderExplorerWouldNotShowIsReported(t *testing.T) {
	f := &fakes{files: map[string]bool{packFolder: false}, fail: errors.New("the network path was not found")}
	result := newOpener(f).Handle(folderRequest())
	if result.OK || result.Error != protocol.ErrLaunchFailed || !strings.Contains(result.Detail, "network path") {
		t.Fatalf("%+v", result)
	}
	if len(f.notes) != 0 {
		t.Fatalf("a balloon for a folder that did not open: %q", f.notes)
	}
}

func TestFoldersCountTowardsTheSameMinuteAsModels(t *testing.T) {
	f := &fakes{files: map[string]bool{packFolder: false, `\\tower\stl_lib\anime\base 2.stl`: true}}
	o := newOpener(f)
	now := time.Now()
	o.Now = func() time.Time { return now }
	o.MaxPerMinute = 2
	if result := o.Handle(openRequest()); !result.OK {
		t.Fatalf("%+v", result)
	}
	if result := o.Handle(folderRequest()); !result.OK {
		t.Fatalf("%+v", result)
	}
	if result := o.Handle(folderRequest()); result.OK || !strings.Contains(result.Detail, "minute") {
		t.Fatalf("%+v", result)
	}
}

func TestAPackNameIsMadePlainBeforeItIsShown(t *testing.T) {
	// The name is the server's, so a NUL or a line break must not reach
	// the balloon; an empty one falls back to the folder's own name.
	for name, want := range map[string]string{
		"Some\x00Pack\nReally":   "Opening Some Pack Really in Explorer.",
		"":                       "Opening Some Pack in Explorer.",
		strings.Repeat("x", 100): "Opening " + strings.Repeat("x", 64) + "… in Explorer.",
	} {
		f := &fakes{files: map[string]bool{packFolder: false}}
		request := folderRequest()
		request.Pack.Name = name
		if result := newOpener(f).Handle(request); !result.OK {
			t.Fatalf("%q: %+v", name, result)
		}
		if len(f.notes) != 1 || f.notes[0] != want {
			t.Errorf("%q: %q", name, f.notes)
		}
		for _, r := range f.notes[0] {
			if unicode.IsControl(r) {
				t.Errorf("%q: a control character reached the balloon", name)
			}
		}
	}
}

func TestAFolderRequestDecodesFromTheServersJSON(t *testing.T) {
	// The shape routes_open.open_folder queues (tests/unit/test_webui_relay.py).
	raw := `{"id": "f9", "kind": "open_folder", "pack": {"id": 3, "name": "Some Pack"},
		"library_root": "/mnt/nas/stl_lib", "path": ["Anime", "Some Pack"],
		"requested_by": "workbench", "requested_at": "2026-09-24T12:00:00Z"}`
	var request protocol.Request
	if err := json.Unmarshal([]byte(raw), &request); err != nil {
		t.Fatal(err)
	}
	if request.Kind != protocol.KindOpenFolder || request.Pack == nil || request.Pack.Name != "Some Pack" ||
		request.Model != nil || len(request.Path) != 2 {
		t.Fatalf("%+v", request)
	}
	f := &fakes{files: map[string]bool{packFolder: false}}
	if result := newOpener(f).Handle(request); !result.OK {
		t.Fatalf("%+v", result)
	}
}

// --- a model's file, selected in its folder ---

const shownFile = `\\tower\stl_lib\league\mr november\base soportes.stl` // as the fakes key it

func showRequest(path ...string) protocol.Request {
	if len(path) == 0 {
		path = []string{"League", "mr november", "BASE SOPORTES.stl"}
	}
	return protocol.Request{
		ID: "s1", Kind: protocol.KindShowFile,
		Model:       &protocol.Model{ID: 21141, PackID: 418, Name: path[len(path)-1], Format: "stl", SizeBytes: 10},
		LibraryRoot: libraryRoot, Path: path, RequestedBy: "workbench",
	}
}

func TestAModelsFileIsShownSelectedInItsFolder(t *testing.T) {
	f := &fakes{files: map[string]bool{shownFile: true}}
	result := newOpener(f).Handle(showRequest())
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.shown) != 1 || f.shown[0] != `\\tower\stl_lib\League\mr november\BASE SOPORTES.stl` {
		t.Fatalf("%q", f.shown)
	}
	if len(f.launched)+len(f.activated)+len(f.explored) != 0 {
		t.Fatalf("showing a file did something else: %+v %+v %q", f.launched, f.activated, f.explored)
	}
	if len(f.notes) != 1 || f.notes[0] != "Showing BASE SOPORTES.stl in Explorer." {
		t.Fatalf("%q", f.notes)
	}
}

func TestAnyKindOfFileIsShownForNoProgramIsHandedIt(t *testing.T) {
	// Nothing about the format is checked: a .lys no slicer here opens,
	// or a file whose name and format disagree, is still only selected.
	path := []string{"League", "mr november", "base.lys"}
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\league\mr november\base.lys`: true}}
	request := showRequest(path...)
	request.Model.Format = "stl"
	if result := newOpener(f).Handle(request); !result.OK || len(f.shown) != 1 {
		t.Fatalf("%+v %q", result, f.shown)
	}
}

func TestAShowFileRequestMustFindAFile(t *testing.T) {
	for name, files := range map[string]map[string]bool{
		"a folder where the file should be": {shownFile: false},
		"nothing there at all":              {},
	} {
		f := &fakes{files: files}
		result := newOpener(f).Handle(showRequest())
		if result.OK || result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, "BASE SOPORTES.stl") {
			t.Errorf("%s: %+v", name, result)
		}
		if len(f.shown) != 0 {
			t.Errorf("%s: shown %q", name, f.shown)
		}
	}
}

func TestAShownFileIsHeldToTheSameChecksAsAnOpenedOne(t *testing.T) {
	cases := []struct {
		name    string
		request protocol.Request
		code    string
	}{
		{"no model", protocol.Request{ID: "s2", Kind: protocol.KindShowFile, LibraryRoot: libraryRoot,
			Path: []string{"League", "mr november", "BASE SOPORTES.stl"}}, protocol.ErrOther},
		{"no path", protocol.Request{ID: "s3", Kind: protocol.KindShowFile, Model: &protocol.Model{ID: 1},
			LibraryRoot: libraryRoot, Path: []string{}}, protocol.ErrOther},
		{"a step out", showRequest("League", "..", "BASE SOPORTES.stl"), protocol.ErrOther},
		{"a name Windows cannot have", showRequest("League", "What?.stl"), protocol.ErrNotFound},
		{"a device name", showRequest("League", "CON"), protocol.ErrOther},
	}
	for _, c := range cases {
		f := &fakes{files: map[string]bool{shownFile: true}}
		result := newOpener(f).Handle(c.request)
		if result.OK || result.Error != c.code {
			t.Errorf("%s: %+v", c.name, result)
		}
		if len(f.shown) != 0 {
			t.Errorf("%s: shown %q", c.name, f.shown)
		}
	}

	other := showRequest()
	other.LibraryRoot = "/mnt/nas/somewhere_else"
	f := &fakes{files: map[string]bool{shownFile: true}}
	if result := newOpener(f).Handle(other); result.OK || result.Error != protocol.ErrNotMapped {
		t.Errorf("another library: %+v", result)
	}
}

func TestAFileExplorerWouldNotShowIsReported(t *testing.T) {
	f := &fakes{files: map[string]bool{shownFile: true}, fail: errors.New("the network path was not found")}
	result := newOpener(f).Handle(showRequest())
	if result.OK || result.Error != protocol.ErrLaunchFailed || !strings.Contains(result.Detail, "network path") {
		t.Fatalf("%+v", result)
	}
	if len(f.notes) != 0 {
		t.Fatalf("a balloon for a file that was not shown: %q", f.notes)
	}
}

func TestShownFilesCountTowardsTheSameMinute(t *testing.T) {
	f := &fakes{files: map[string]bool{shownFile: true, packFolder: false}}
	o := newOpener(f)
	now := time.Now()
	o.Now = func() time.Time { return now }
	o.MaxPerMinute = 2
	if result := o.Handle(folderRequest()); !result.OK {
		t.Fatalf("%+v", result)
	}
	if result := o.Handle(showRequest()); !result.OK {
		t.Fatalf("%+v", result)
	}
	if result := o.Handle(showRequest()); result.OK || !strings.Contains(result.Detail, "minute") {
		t.Fatalf("%+v", result)
	}
}

func TestAShowFileRequestDecodesFromTheServersJSON(t *testing.T) {
	// The shape routes_open.show_file queues (tests/unit/test_webui_relay.py).
	raw := `{"id": "s9", "kind": "show_file",
		"model": {"id": 21141, "pack_id": 418, "name": "BASE SOPORTES.stl", "format": "stl",
			"technology": null, "size_bytes": 37321184},
		"library_root": "/mnt/nas/stl_lib", "path": ["League", "mr november", "BASE SOPORTES.stl"],
		"requested_by": "workbench", "requested_at": "2026-10-30T12:00:00Z"}`
	var request protocol.Request
	if err := json.Unmarshal([]byte(raw), &request); err != nil {
		t.Fatal(err)
	}
	if request.Kind != protocol.KindShowFile || request.Model == nil || request.Slicer != "" || len(request.Path) != 3 {
		t.Fatalf("%+v", request)
	}
	f := &fakes{files: map[string]bool{shownFile: true}}
	if result := newOpener(f).Handle(request); !result.OK {
		t.Fatalf("%+v", result)
	}
}

// --- the models ticked on a pack page -----------------------------------

var kitFiles = map[string]bool{
	`\\tower\stl_lib\anime\kit\arm.stl`:    true,
	`\\tower\stl_lib\anime\kit\base 2.stl`: true,
	`\\tower\stl_lib\anime\kit\plate.3mf`:  true,
}

func kit(name string) []string { return []string{"Anime", "Kit", name} }

func modelsRequest(slicer string, paths ...[]string) protocol.Request {
	req := protocol.Request{
		ID: "m1", Kind: protocol.KindOpenModels, Slicer: slicer, LibraryRoot: libraryRoot,
		Pack: &protocol.Pack{ID: 3, Name: "Kit"}, RequestedBy: "workbench",
	}
	for i, path := range paths {
		name := path[len(path)-1]
		req.Models = append(req.Models, protocol.ModelFile{
			Model: protocol.Model{ID: 10 + i, PackID: 3, Name: name, Format: winpath.Ext(name), SizeBytes: 10},
			Path:  path,
		})
	}
	return req
}

func copyFiles(files map[string]bool) map[string]bool {
	out := map[string]bool{}
	for k, v := range files {
		out[k] = v
	}
	return out
}

func TestSeveralModelsOpenInOneLaunch(t *testing.T) {
	f := &fakes{files: kitFiles}
	result := newOpener(f).Handle(modelsRequest("prusaslicer", kit("Arm.stl"), kit("Base 2.stl"), kit("Plate.3mf")))
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	// ONE launch with every path: Cura, reached with --single-instance,
	// clears its plate for each launch, so one per model would leave it
	// holding the last.
	if len(f.launched) != 1 {
		t.Fatalf("%+v", f.launched)
	}
	want := []string{"--single-instance",
		`\\tower\stl_lib\Anime\Kit\Arm.stl`, `\\tower\stl_lib\Anime\Kit\Base 2.stl`, `\\tower\stl_lib\Anime\Kit\Plate.3mf`}
	if strings.Join(f.launched[0].args, "|") != strings.Join(want, "|") {
		t.Errorf("%q", f.launched[0].args)
	}
	if f.launched[0].dir != `C:\Program Files\Prusa3D\PrusaSlicer` {
		t.Error(f.launched[0].dir)
	}
	if len(f.notes) != 1 || f.notes[0] != "Opening 3 models from Kit in PrusaSlicer." {
		t.Errorf("%q", f.notes)
	}
}

func TestOneFileThatFailsACheckStopsTheLot(t *testing.T) {
	cases := []struct {
		name   string
		req    protocol.Request
		code   string
		detail string
	}{
		{"missing", modelsRequest("prusaslicer", kit("Arm.stl"), kit("Gone.stl")),
			protocol.ErrNotFound, `Gone.stl: \\tower\stl_lib\Anime\Kit\Gone.stl`},
		{"a format the slicer does not open", modelsRequest("chitubox", kit("Arm.stl"), kit("Plate.3mf")),
			protocol.ErrUnsupportedFormat, "Plate.3mf: CHITUBOX does not open .3mf files"},
		{"a name that says otherwise", func() protocol.Request {
			r := modelsRequest("prusaslicer", kit("Arm.stl"), kit("Arm.stl"))
			r.Models[1].Path = kit("settings.ini")
			return r
		}(), protocol.ErrUnsupportedFormat, "settings.ini: the file is a .ini, not a .stl"},
		{"climbs out", modelsRequest("prusaslicer", kit("Arm.stl"), []string{"..", "secret.stl"}),
			protocol.ErrOther, "secret.stl: "},
		{"no path", func() protocol.Request {
			r := modelsRequest("prusaslicer", kit("Arm.stl"), kit("Base 2.stl"))
			r.Models[1].Path = nil
			return r
		}(), protocol.ErrUnsupportedFormat, "a model: "},
		{"another library", func() protocol.Request {
			r := modelsRequest("prusaslicer", kit("Arm.stl"))
			r.LibraryRoot = "/mnt/elsewhere"
			return r
		}(), protocol.ErrNotMapped, "Arm.stl: no folder is set for the server's library /mnt/elsewhere"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			f := &fakes{files: kitFiles}
			o := newOpener(f)
			o.MaxPerMinute = 1
			result := o.Handle(c.req)
			if result.OK || result.Error != c.code || !strings.HasPrefix(result.Detail, c.detail) {
				t.Fatalf("want %s %q, got %+v", c.code, c.detail, result)
			}
			if len(f.launched)+len(f.activated) != 0 || len(f.notes) != 0 {
				t.Fatalf("nothing may start after a refusal: %+v %+v %q", f.launched, f.activated, f.notes)
			}
			// And the refusal did not spend the minute's one start.
			if again := o.Handle(modelsRequest("prusaslicer", kit("Arm.stl"))); !again.OK {
				t.Fatalf("%+v", again)
			}
		})
	}
}

func TestAFullwidthQuoteInOneNameStopsTheLot(t *testing.T) {
	files := copyFiles(kitFiles)
	files[`\\tower\stl_lib\anime\kit\say ＂hi＂.stl`] = true
	f := &fakes{files: files, bestFit: true}
	result := newOpener(f).Handle(modelsRequest("prusaslicer", kit("Arm.stl"), kit("Say ＂hi＂.stl")))
	if result.OK || result.Error != protocol.ErrOther || !strings.Contains(result.Detail, "cannot be passed safely") {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 0 {
		t.Fatalf("%+v", f.launched)
	}
}

func TestASelectionIsOneStartOfTheMinutes(t *testing.T) {
	f := &fakes{files: kitFiles}
	o := newOpener(f)
	o.MaxPerMinute = 2
	three := modelsRequest("prusaslicer", kit("Arm.stl"), kit("Base 2.stl"), kit("Plate.3mf"))
	for i := 0; i < 2; i++ {
		if result := o.Handle(three); !result.OK {
			t.Fatalf("selection %d: %+v", i+1, result)
		}
	}
	if result := o.Handle(three); result.OK || !strings.Contains(result.Detail, "too many") {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 2 {
		t.Fatalf("%+v", f.launched)
	}
}

func TestNoFilesOrTooManyAreRefused(t *testing.T) {
	f := &fakes{files: kitFiles}
	if result := newOpener(f).Handle(modelsRequest("prusaslicer")); result.OK || result.Error != protocol.ErrOther {
		t.Fatalf("%+v", result)
	}
	var eleven [][]string
	for i := 0; i < MaxFilesPerOpen+1; i++ {
		eleven = append(eleven, kit("Arm.stl"))
	}
	result := newOpener(f).Handle(modelsRequest("prusaslicer", eleven...))
	if result.OK || !strings.Contains(result.Detail, "11 models were sent; this helper opens up to 10 at once") {
		t.Fatalf("%+v", result)
	}
	if MaxFilesPerOpen != 10 {
		t.Errorf("the number is 10, not %d", MaxFilesPerOpen)
	}
	if len(f.launched) != 0 {
		t.Fatalf("%+v", f.launched)
	}
}

func TestAStoreSlicerGetsOneActivationWithEveryPath(t *testing.T) {
	f := &fakes{files: kitFiles}
	result := newOpener(f).Handle(modelsRequest("orcaslicer", kit("Arm.stl"), kit("Plate.3mf")))
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 0 || len(f.activated) != 1 {
		t.Fatalf("%+v %+v", f.launched, f.activated)
	}
	got := f.activated[0]
	if got.appID != orcaAppID || strings.Join(got.args, "|") != `\\tower\stl_lib\Anime\Kit\Arm.stl|\\tower\stl_lib\Anime\Kit\Plate.3mf` {
		t.Fatalf("%+v", got)
	}
}

func TestACommandLineWindowsWouldRefuseIsRefusedFirst(t *testing.T) {
	files := map[string]bool{}
	var paths [][]string
	for i := 0; i < MaxFilesPerOpen; i++ {
		var path []string
		for d := 0; d < 13; d++ {
			path = append(path, strings.Repeat(string(rune('a'+d)), 250))
		}
		path = append(path, fmt.Sprintf("part %d.stl", i))
		paths = append(paths, path)
		files[strings.ToLower(winpath.Join(`\\tower\stl_lib`, path...))] = true
	}
	f := &fakes{files: files}
	result := newOpener(f).Handle(modelsRequest("prusaslicer", paths...))
	if result.OK || result.Error != protocol.ErrOther || !strings.Contains(result.Detail, "Windows takes 32766") {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 0 {
		t.Fatalf("%d launched", len(f.launched))
	}
}

func TestTheSameFileTwiceIsOpenedOnce(t *testing.T) {
	f := &fakes{files: kitFiles}
	result := newOpener(f).Handle(modelsRequest("prusaslicer", kit("Arm.stl"), kit("Arm.stl")))
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 1 || len(f.launched[0].args) != 2 {
		t.Fatalf("%+v", f.launched)
	}
	if f.notes[0] != "Opening Arm.stl in PrusaSlicer." {
		t.Errorf("%q", f.notes)
	}
}

// On the server's share two names that differ only in capitals are two
// files, and the server sends both only when both are in the pack.
func TestTwoFilesWhoseNamesDifferOnlyInCapitalsAreBothOpened(t *testing.T) {
	f := &fakes{files: kitFiles}
	result := newOpener(f).Handle(modelsRequest("prusaslicer", kit("Arm.stl"), kit("ARM.STL")))
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 1 || strings.Join(f.launched[0].args[1:], "|") != `\\tower\stl_lib\Anime\Kit\Arm.stl|\\tower\stl_lib\Anime\Kit\ARM.STL` {
		t.Fatalf("%+v", f.launched)
	}
	if f.notes[0] != "Opening 2 models from Kit in PrusaSlicer." {
		t.Errorf("%q", f.notes)
	}
}

func TestThePackNameInTheBalloonIsMadePlain(t *testing.T) {
	f := &fakes{files: kitFiles}
	req := modelsRequest("prusaslicer", kit("Arm.stl"), kit("Base 2.stl"))
	req.Pack.Name = "Kit\x00\r\n" + strings.Repeat("x", 100)
	if result := newOpener(f).Handle(req); !result.OK {
		t.Fatalf("%+v", result)
	}
	note := f.notes[0]
	if strings.ContainsAny(note, "\x00\r\n") || len([]rune(note)) > 120 {
		t.Fatalf("%q", note)
	}
	req.Pack = nil
	f.notes = nil
	newOpener(f).Handle(req)
	if f.notes[0] != "Opening 2 models in PrusaSlicer." {
		t.Fatalf("%q", f.notes)
	}
}

func TestAnOpenModelsRequestDecodesFromTheServersJSON(t *testing.T) {
	// The shape routes_open.open_selected queues (tests/unit/test_webui_relay.py).
	raw := `{"id": "m9", "kind": "open_models", "slicer": "prusaslicer",
		"pack": {"id": 3, "name": "Kit"},
		"models": [
			{"id": 11, "pack_id": 3, "name": "Arm.stl", "format": "stl", "technology": "resin",
			 "size_bytes": 10, "path": ["Anime", "Kit", "Arm.stl"]},
			{"id": 12, "pack_id": 3, "name": "Plate.3mf", "format": "3mf", "technology": null,
			 "size_bytes": 10, "path": ["Anime", "Kit", "Plate.3mf"]}
		],
		"library_root": "/mnt/nas/stl_lib",
		"requested_by": "workbench", "requested_at": "2026-09-24T12:00:00Z"}`
	var request protocol.Request
	if err := json.Unmarshal([]byte(raw), &request); err != nil {
		t.Fatal(err)
	}
	if request.Kind != protocol.KindOpenModels || len(request.Models) != 2 || request.Model != nil || request.Path != nil {
		t.Fatalf("%+v", request)
	}
	if m := request.Models[0]; m.ID != 11 || m.Format != "stl" || *m.Technology != "resin" || len(m.Path) != 3 {
		t.Fatalf("%+v", m)
	}
	f := &fakes{files: kitFiles}
	if result := newOpener(f).Handle(request); !result.OK {
		t.Fatalf("%+v", result)
	}
}

func TestEveryKindThisHelperDeclaresIsHandled(t *testing.T) {
	// What app.go declares with each wait: a kind declared but not
	// handled would be handed over and answered "does not know how to".
	for _, kind := range Kinds {
		result := newOpener(&fakes{}).Handle(protocol.Request{Kind: kind})
		if result.Error == protocol.ErrUnsupported {
			t.Errorf("%s is declared but not handled: %+v", kind, result)
		}
	}
}

// TestASandboxedSlicerIsStartedItsOwnWay: a Flatpak or a Snap slicer
// goes through every check a program does, and is then handed to the
// desktop with its own arguments and the files apart, so a Flatpak's
// files can be put through the document portal and a Snap's checked
// first.
func TestASandboxedSlicerIsStartedItsOwnWay(t *testing.T) {
	flathub := slicers.Slicer{
		ID: "prusaslicer", Name: "PrusaSlicer", Program: "/var/lib/flatpak/exports/bin/com.prusa3d.PrusaSlicer",
		AppID: "com.prusa3d.PrusaSlicer", Sandbox: slicers.SandboxFlatpak, Form: "Flathub",
		Args: []string{"--single-instance"}, Formats: []string{"stl", "3mf"}, Enabled: true,
	}
	f := &fakes{files: kitFiles}
	o := newOpener(f)
	o.Slicers = func() []slicers.Slicer { return []slicers.Slicer{flathub} }
	// The Flatpak's exported program is no .exe; this platform says it is
	// a program.
	o.Files = programs{f}

	result := o.Handle(modelsRequest("prusaslicer", kit("Arm.stl"), kit("Plate.3mf")))
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 0 || len(f.activated) != 0 || len(f.sandboxed) != 1 {
		t.Fatalf("launched %+v, activated %+v, sandboxed %+v", f.launched, f.activated, f.sandboxed)
	}
	got := f.sandboxed[0]
	if got.slicer != "prusaslicer" || strings.Join(got.args, "|") != "--single-instance" ||
		strings.Join(got.files, "|") != `\\tower\stl_lib\Anime\Kit\Arm.stl|\\tower\stl_lib\Anime\Kit\Plate.3mf` {
		t.Errorf("%+v", got)
	}

	// Its refusal - a Snap that cannot read the folder - is what the
	// person reads.
	f.fail = errors.New("OrcaSlicer (Snap) cannot read this folder.")
	result = o.Handle(openRequest("Anime", "Kit", "Arm.stl"))
	if result.OK || result.Error != protocol.ErrLaunchFailed || result.Detail != "OrcaSlicer (Snap) cannot read this folder." {
		t.Errorf("%+v", result)
	}
}

// programs is fakes on a platform where any file is a program.
type programs struct{ *fakes }

func (programs) IsProgram(string) bool { return true }

func TestNotAProgramIsSaidInThePlatformsWords(t *testing.T) {
	f := &fakes{files: map[string]bool{`\\tower\stl_lib\anime\base 2.stl`: true}}
	o := newOpener(f)
	o.NotAProgram = "is not allowed to run as a program"
	o.Slicers = func() []slicers.Slicer {
		return []slicers.Slicer{{ID: "lychee", Name: "Lychee Slicer", Program: "/home/u/Downloads/Lychee.AppImage",
			Formats: []string{"stl"}, Enabled: true}}
	}
	req := openRequest()
	req.Slicer = "lychee"
	result := o.Handle(req)
	if result.OK || result.Detail != "Lychee Slicer is set to Lychee.AppImage, which is not allowed to run as a program" {
		t.Errorf("%+v", result)
	}
}

// TestADeadShareFolderIsAShareThatIsClosed: a share's FUSE folder that
// outlived its program at a logout - kio-fuse's, gvfs's - answers
// "transport endpoint is not connected", not "no such file", and is a
// share that is not open all the same; one the desktop can open again is
// share_closed.
func TestADeadShareFolderIsAShareThatIsClosed(t *testing.T) {
	dead := &deadShare{}
	o := newOpener(&dead.fakes)
	o.Files = dead
	result := o.Handle(openRequest())
	if result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, "is its share open on this computer?") {
		t.Errorf("a dead share folder: %+v", result)
	}
	o.Libraries = func() []Library {
		return []Library{{ServerRoot: libraryRoot, Local: `\\tower\stl_lib`, Share: "smb://tower/stl_lib"}}
	}
	result = o.Handle(openRequest())
	if result.Error != protocol.ErrShareClosed || !strings.Contains(result.Detail, "its share, smb://tower/stl_lib, is not open") {
		t.Errorf("a dead share folder the desktop can open again: %+v", result)
	}
}

// TestAShareThisAccountMayNotEnterIsClosed: on a Mac, another account's
// share can be open at the folder this account's library was at, and
// refuses this account. With the library's folder refused too, the share
// is closed for this account and is offered to be opened; a file refused
// in a library this account can read is only that file.
func TestAShareThisAccountMayNotEnterIsClosed(t *testing.T) {
	theirs := &refusedShare{}
	o := newOpener(&theirs.fakes)
	o.Files = theirs
	o.Libraries = func() []Library {
		return []Library{{ServerRoot: libraryRoot, Local: "/Volumes/stl_lib", Share: "smb://tower/stl_lib"}}
	}
	result := o.Handle(openRequest())
	if result.Error != protocol.ErrShareClosed || !strings.Contains(result.Detail, "its share, smb://tower/stl_lib, is not open") {
		t.Errorf("another account's share: %+v", result)
	}
	o.Libraries = func() []Library { return []Library{{ServerRoot: libraryRoot, Local: "/Volumes/stl_lib"}} }
	result = o.Handle(openRequest())
	if result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, "permission denied") {
		t.Errorf("a refused folder on no share the helper knows: %+v", result)
	}
	theirs.libraryReadable = true
	o.Libraries = func() []Library {
		return []Library{{ServerRoot: libraryRoot, Local: "/Volumes/stl_lib", Share: "smb://tower/stl_lib"}}
	}
	result = o.Handle(openRequest())
	if result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, "permission denied") {
		t.Errorf("one refused file: %+v", result)
	}
}

// refusedShare refuses every look, as another account's share does, but
// the library's own folder where libraryReadable.
type refusedShare struct {
	fakes
	libraryReadable bool
}

func (r *refusedShare) IsRegularFile(string) (bool, error) { return false, syscall.EACCES }
func (r *refusedShare) IsDirectory(path string) (bool, error) {
	if r.libraryReadable && path == "/Volumes/stl_lib" {
		return true, nil
	}
	return false, syscall.EACCES
}

// deadShare answers every look as a FUSE folder whose program is gone.
type deadShare struct{ fakes }

func (d *deadShare) IsRegularFile(string) (bool, error) { return false, syscall.ENOTCONN }
func (d *deadShare) IsDirectory(string) (bool, error)   { return false, syscall.ENOTCONN }

// --- the server's download folder ---

const (
	downloadsRoot   = "/mnt/nas/stl_dl"
	downloadsFolder = `\\tower\stl_dl`
)

func downloadsOpener(f *fakes) *Opener {
	o := newOpener(f)
	o.Downloads = func() (Library, bool) {
		return Library{ServerRoot: downloadsRoot, Local: downloadsFolder}, true
	}
	return o
}

// TestTheDownloadFolderIsShownInExplorer, from the JSON the server queues
// (tests/unit/test_webui_open_downloads.py).
func TestTheDownloadFolderIsShownInExplorer(t *testing.T) {
	raw := `{"id": "d1", "kind": "open_downloads", "library_root": "/mnt/nas/stl_dl",
		"requested_by": "workbench", "requested_at": "2026-12-13T12:00:00Z"}`
	var request protocol.Request
	if err := json.Unmarshal([]byte(raw), &request); err != nil {
		t.Fatal(err)
	}
	f := &fakes{files: map[string]bool{downloadsFolder: false}}
	if result := downloadsOpener(f).Handle(request); !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.explored) != 1 || f.explored[0] != downloadsFolder || len(f.launched)+len(f.shown) != 0 {
		t.Errorf("explored %q, launched %+v, shown %q", f.explored, f.launched, f.shown)
	}
	if len(f.notes) != 1 || f.notes[0] != "Opening the download folder in Explorer." {
		t.Errorf("%q", f.notes)
	}
}

// TestTheDownloadFolderIsThisComputersOwn: a request for another root, or
// to a computer with no folder for it, opens nothing, and a path the
// request carries is not followed.
func TestTheDownloadFolderIsThisComputersOwn(t *testing.T) {
	request := protocol.Request{ID: "d1", Kind: protocol.KindOpenDownloads, LibraryRoot: downloadsRoot}
	f := &fakes{files: map[string]bool{downloadsFolder: false}}
	if result := newOpener(f).Handle(request); result.Error != protocol.ErrNotMapped {
		t.Errorf("no folder set: %+v", result)
	}
	elsewhere := request
	elsewhere.LibraryRoot = libraryRoot
	if result := downloadsOpener(f).Handle(elsewhere); result.Error != protocol.ErrNotMapped {
		t.Errorf("a library's root: %+v", result)
	}
	if len(f.explored) != 0 {
		t.Fatalf("opened %q", f.explored)
	}
	within := request
	within.Path = []string{"..", "Software"}
	if result := downloadsOpener(f).Handle(within); !result.OK || f.explored[0] != downloadsFolder {
		t.Errorf("%+v, opened %q", result, f.explored)
	}
}

// TestNoFileInTheDownloadFolderIsOpened: only open_downloads reaches it.
// A model, a folder or a file named under its root is refused as under a
// library this computer has no folder for.
func TestNoFileInTheDownloadFolderIsOpened(t *testing.T) {
	f := &fakes{files: map[string]bool{downloadsFolder: false, downloadsFolder + `\part.stl`: true, downloadsFolder + `\pack`: false}}
	o := downloadsOpener(f)
	model := openRequest()
	model.LibraryRoot, model.Path = downloadsRoot, []string{"part.stl"}
	shown := showRequest("part.stl")
	shown.LibraryRoot = downloadsRoot
	folder := protocol.Request{ID: "f1", Kind: protocol.KindOpenFolder, Pack: &protocol.Pack{Name: "pack"},
		LibraryRoot: downloadsRoot, Path: []string{"pack"}}
	for _, request := range []protocol.Request{model, shown, folder} {
		if result := o.Handle(request); result.Error != protocol.ErrNotMapped {
			t.Errorf("%s: %+v", request.Kind, result)
		}
	}
	if len(f.launched)+len(f.explored)+len(f.shown) != 0 {
		t.Errorf("launched %+v, explored %q, shown %q", f.launched, f.explored, f.shown)
	}
}

// TestADownloadFolderThatIsNotThereSaysWhy: a file in its place, its
// share closed where the desktop can open it again, and where it cannot.
func TestADownloadFolderThatIsNotThereSaysWhy(t *testing.T) {
	request := protocol.Request{ID: "d1", Kind: protocol.KindOpenDownloads, LibraryRoot: downloadsRoot}
	if result := downloadsOpener(&fakes{files: map[string]bool{downloadsFolder: true}}).Handle(request); result.Error != protocol.ErrNotFound {
		t.Errorf("a file: %+v", result)
	}
	dead := &deadShare{}
	o := downloadsOpener(&dead.fakes)
	o.Files = dead
	if result := o.Handle(request); result.Error != protocol.ErrNotFound ||
		!strings.HasSuffix(result.Detail, "the folder is not there: is its share open on this computer?") {
		t.Errorf("closed: %+v", result)
	}
	o.Downloads = func() (Library, bool) {
		return Library{ServerRoot: downloadsRoot, Local: downloadsFolder, Share: "smb://tower/stl_dl"}, true
	}
	if result := o.Handle(request); result.Error != protocol.ErrShareClosed {
		t.Errorf("closed, and one the desktop opens: %+v", result)
	}
}

// --- a print's file ---

const (
	printsRoot   = "/mnt/nas/software/Prints"
	printsFolder = `\\tower\Software\Prints`
	printFile    = printsFolder + `\FDM\Flowers\rose.gcode`
)

func printsOpener(f *fakes) *Opener {
	o := newOpener(f)
	o.Prints = func() []Library {
		return []Library{{ServerRoot: "/mnt/resin", Local: `R:\`}, {ServerRoot: printsRoot, Local: printsFolder, Called: "the print folder"}}
	}
	return o
}

func printRequest(root string, path ...string) protocol.Request {
	return protocol.Request{ID: "p1", Kind: protocol.KindShowPrint, Print: &protocol.Print{ID: 52, Name: path[len(path)-1]},
		LibraryRoot: root, Path: path}
}

// TestAPrintsFileIsShownSelectedInItsFolder, from the JSON the server
// queues (tests/unit/test_webui_open_prints.py).
func TestAPrintsFileIsShownSelectedInItsFolder(t *testing.T) {
	raw := `{"id": "p1", "kind": "show_print", "print": {"id": 52, "name": "rose.gcode"},
		"library_root": "/mnt/nas/software/Prints", "path": ["FDM", "Flowers", "rose.gcode"],
		"requested_by": "workbench", "requested_at": "2026-12-14T12:00:00Z"}`
	var request protocol.Request
	if err := json.Unmarshal([]byte(raw), &request); err != nil {
		t.Fatal(err)
	}
	f := &fakes{files: map[string]bool{strings.ToLower(printFile): true}}
	if result := printsOpener(f).Handle(request); !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.shown) != 1 || f.shown[0] != printFile || len(f.launched)+len(f.explored) != 0 {
		t.Errorf("shown %q, launched %+v, explored %q", f.shown, f.launched, f.explored)
	}
	if len(f.notes) != 1 || f.notes[0] != "Showing rose.gcode in Explorer." {
		t.Errorf("%q", f.notes)
	}
}

// TestAPrintInALibraryIsShownThroughTheLibrary: its root is the
// library's, which this computer has a folder for already.
func TestAPrintInALibraryIsShownThroughTheLibrary(t *testing.T) {
	f := &fakes{files: map[string]bool{shownFile: true}}
	if result := newOpener(f).Handle(printRequest(libraryRoot, "League", "mr november", "BASE SOPORTES.stl")); !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.shown) != 1 || strings.ToLower(f.shown[0]) != shownFile {
		t.Errorf("shown %q", f.shown)
	}
}

// TestAPrintsFileIsOnlyEverShown: a print folder is reached by show_print
// alone, and no path leads out of it.
func TestAPrintsFileIsOnlyEverShown(t *testing.T) {
	f := &fakes{files: map[string]bool{strings.ToLower(printsFolder): false, strings.ToLower(printFile): true,
		strings.ToLower(printsFolder) + `\part.stl`: true, `\\tower\software\secret.gcode`: true}}
	o := printsOpener(f)
	model := openRequest()
	model.LibraryRoot, model.Path = printsRoot, []string{"part.stl"}
	shown := showRequest("part.stl")
	shown.LibraryRoot = printsRoot
	for _, request := range []protocol.Request{model, shown, printRequest("/mnt/elsewhere", "part.stl"), printRequest("", "part.stl")} {
		if result := o.Handle(request); result.Error != protocol.ErrNotMapped {
			t.Errorf("%s under %q: %+v", request.Kind, request.LibraryRoot, result)
		}
	}
	for _, path := range [][]string{{"..", "secret.gcode"}, {"FDM", `..\..\secret.gcode`}} {
		if result := o.Handle(printRequest(printsRoot, path...)); result.OK {
			t.Errorf("%q: %+v", path, result)
		}
	}
	nameless := printRequest(printsRoot, "FDM", "Flowers", "rose.gcode")
	nameless.Print = nil
	if result := o.Handle(nameless); result.OK {
		t.Errorf("no print named: %+v", result)
	}
	if len(f.launched)+len(f.explored)+len(f.shown) != 0 {
		t.Errorf("launched %+v, explored %q, shown %q", f.launched, f.explored, f.shown)
	}
}

// TestAPrintThatIsNotThereSaysWhy: the file gone from an open folder, and
// the folder itself not there, by its own name.
func TestAPrintThatIsNotThereSaysWhy(t *testing.T) {
	request := printRequest(printsRoot, "FDM", "Flowers", "rose.gcode")
	if result := printsOpener(&fakes{files: map[string]bool{strings.ToLower(printsFolder): false}}).Handle(request); result.Error != protocol.ErrNotFound ||
		!strings.HasPrefix(result.Detail, printFile) || strings.Contains(result.Detail, "print folder") {
		t.Errorf("the file gone: %+v", result)
	}
	dead := &deadShare{}
	o := printsOpener(&dead.fakes)
	o.Files = dead
	if result := o.Handle(request); result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, "the print folder is not there") {
		t.Errorf("closed: %+v", result)
	}
}

// --- a sliced file ------------------------------------------------------

const viewerProgram = `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe`

// slicedOpener has the G-code Viewer, and a program that opens a sliced
// plate in the container of a 3MF.
func slicedOpener(f *fakes) *Opener {
	o := printsOpener(f)
	list := []slicers.Slicer{
		{ID: "prusaslicer", Name: "PrusaSlicer", Program: viewerProgram, Formats: []string{"stl", "3mf"}, Enabled: true},
		{ID: "prusa-gcodeviewer", Name: "PrusaSlicer G-code Viewer", Program: viewerProgram, Args: []string{"--gcodeviewer"},
			Formats: []string{"gcode", "bgcode"}, Enabled: true},
		{ID: "bambustudio", Name: "Bambu Studio", Program: `C:\Bambu\bambu-studio.exe`, Formats: []string{"3mf", "gcode", "gcode.3mf"}, Enabled: true},
	}
	o.Slicers = func() []slicers.Slicer { return list }
	return o
}

func slicedRequest(slicer, format, root string, path ...string) protocol.Request {
	return protocol.Request{ID: "g1", Kind: protocol.KindOpenSliced, Slicer: slicer, LibraryRoot: root, Path: path,
		File: &protocol.File{Name: path[len(path)-1], Format: format, SizeBytes: 10}}
}

// TestASlicedFileOpensInTheViewer, from the JSON the server queues
// (tests/unit/test_webui_open_sliced.py): one in a library, and one in a
// print folder.
func TestASlicedFileOpensInTheViewer(t *testing.T) {
	raw := `{"id": "g1", "kind": "open_sliced", "slicer": "prusa-gcodeviewer",
		"file": {"name": "rose.gcode", "format": "gcode", "size_bytes": 88995},
		"library_root": "/mnt/nas/software/Prints", "path": ["FDM", "Flowers", "rose.gcode"],
		"requested_by": "workbench", "requested_at": "2027-01-01T12:00:00Z"}`
	var request protocol.Request
	if err := json.Unmarshal([]byte(raw), &request); err != nil {
		t.Fatal(err)
	}
	f := &fakes{files: map[string]bool{strings.ToLower(printFile): true, `\\tower\stl_lib\anime\tower.gcode`: true}}
	o := slicedOpener(f)
	if result := o.Handle(request); !result.OK {
		t.Fatalf("%+v", result)
	}
	if result := o.Handle(slicedRequest("prusa-gcodeviewer", "gcode", libraryRoot, "Anime", "tower.gcode")); !result.OK {
		t.Fatalf("%+v", result)
	}
	if len(f.launched) != 2 || f.launched[0].program != viewerProgram ||
		!slices.Equal(f.launched[0].args, []string{"--gcodeviewer", printFile}) ||
		!slices.Equal(f.launched[1].args, []string{"--gcodeviewer", `\\tower\stl_lib\Anime\tower.gcode`}) {
		t.Errorf("%+v", f.launched)
	}
	if f.notes[0] != "Opening rose.gcode in PrusaSlicer G-code Viewer." {
		t.Errorf("%q", f.notes)
	}
}

// TestASlicedFileIsHeldToTheSameChecksAsAModel: nothing starts for a
// format the program does not open, a name of another format, a path out of
// the folder, a folder this computer does not have, or no file named.
func TestASlicedFileIsHeldToTheSameChecksAsAModel(t *testing.T) {
	f := &fakes{files: map[string]bool{strings.ToLower(printFile): true, strings.ToLower(printsFolder) + `\x.ini`: true,
		strings.ToLower(printsFolder) + `\fdm\folder.gcode`: false, `\\tower\software\secret.gcode`: true}}
	o := slicedOpener(f)
	for name, c := range map[string]struct {
		request protocol.Request
		want    string
	}{
		"a format it does not open": {slicedRequest("prusa-gcodeviewer", "ctb", printsRoot, "x.ctb"), protocol.ErrUnsupportedFormat},
		"another format by name":    {slicedRequest("prusa-gcodeviewer", "gcode", printsRoot, "x.ini"), protocol.ErrUnsupportedFormat},
		"a model's slicer":          {slicedRequest("prusaslicer", "gcode", printsRoot, "FDM", "Flowers", "rose.gcode"), protocol.ErrUnsupportedFormat},
		"no such program":           {slicedRequest("uvtools", "gcode", printsRoot, "FDM", "Flowers", "rose.gcode"), protocol.ErrUnknownSlicer},
		"no folder for it":          {slicedRequest("prusa-gcodeviewer", "gcode", "/mnt/elsewhere", "rose.gcode"), protocol.ErrNotMapped},
		"out of the folder":         {slicedRequest("prusa-gcodeviewer", "gcode", printsRoot, "..", "secret.gcode"), protocol.ErrOther},
		"a file that is not there":  {slicedRequest("prusa-gcodeviewer", "gcode", printsRoot, "gone.gcode"), protocol.ErrNotFound},
		"a folder":                  {slicedRequest("prusa-gcodeviewer", "gcode", printsRoot, "FDM", "folder.gcode"), protocol.ErrNotFound},
		"no file named": {protocol.Request{ID: "g2", Kind: protocol.KindOpenSliced, Slicer: "prusa-gcodeviewer",
			LibraryRoot: printsRoot, Path: []string{"FDM", "Flowers", "rose.gcode"}}, protocol.ErrOther},
	} {
		if result := o.Handle(c.request); result.OK || result.Error != c.want {
			t.Errorf("%s: %+v, want %s", name, result, c.want)
		}
	}
	if len(f.launched) != 0 {
		t.Errorf("%+v", f.launched)
	}
}

// TestAPlateInTheContainerOfA3MFIsAFormatOfItsOwn: a program that opens a
// .3mf is not handed a .gcode.3mf, whatever the server calls the file.
func TestAPlateInTheContainerOfA3MFIsAFormatOfItsOwn(t *testing.T) {
	plate := `\\tower\stl_lib\anime\mask_plate_1.gcode.3mf`
	f := &fakes{files: map[string]bool{plate: true, `\\tower\stl_lib\anime\mask.3mf`: true}}
	o := slicedOpener(f)
	path := []string{"Anime", "Mask_plate_1.GCODE.3mf"}
	for _, slicer := range []string{"prusaslicer", "bambustudio"} {
		if result := o.Handle(slicedRequest(slicer, "3mf", libraryRoot, path...)); result.Error != protocol.ErrUnsupportedFormat {
			t.Errorf("%s, as a 3mf: %+v", slicer, result)
		}
		model := openRequest(path...)
		model.Slicer, model.Model.Format = slicer, "3mf"
		if result := o.Handle(model); result.Error != protocol.ErrUnsupportedFormat {
			t.Errorf("%s, as a model: %+v", slicer, result)
		}
	}
	if result := o.Handle(slicedRequest("bambustudio", "gcode.3mf", libraryRoot, path...)); !result.OK {
		t.Errorf("%+v", result)
	}
	if result := o.Handle(slicedRequest("bambustudio", "gcode.3mf", libraryRoot, "Anime", "Mask.3mf")); result.Error != protocol.ErrUnsupportedFormat {
		t.Errorf("a project as a plate: %+v", result)
	}
	if len(f.launched) != 1 {
		t.Errorf("%+v", f.launched)
	}
}

// --- a document ---------------------------------------------------------

func documentRequest(root string, path ...string) protocol.Request {
	return protocol.Request{ID: "d1", Kind: protocol.KindOpenDocument, LibraryRoot: root, Path: path,
		File: &protocol.File{Name: path[len(path)-1], SizeBytes: 10}}
}

// TestADocumentOpensInItsDefaultProgram, from the JSON the server queues
// (tests/unit/test_webui_open_document.py): the library's own file is handed
// over, and no slicer is asked for.
func TestADocumentOpensInItsDefaultProgram(t *testing.T) {
	raw := `{"id": "d1", "kind": "open_document",
		"file": {"name": "Read me.TXT", "format": "txt", "size_bytes": 512},
		"library_root": "/mnt/nas/stl_lib", "path": ["Anime", "Mask", "Read me.TXT"],
		"requested_by": "workbench", "requested_at": "2027-01-01T12:00:00Z"}`
	var request protocol.Request
	if err := json.Unmarshal([]byte(raw), &request); err != nil {
		t.Fatal(err)
	}
	request.LibraryRoot = libraryRoot
	f := &fakes{files: map[string]bool{}}
	want := []string{}
	for _, name := range []string{"Read me.TXT", "Assembly.pdf", "notes.v2.md"} {
		path := `\\tower\stl_lib\Anime\Mask\` + name
		f.files[strings.ToLower(path)] = true
		want = append(want, path)
	}
	o := newOpener(f)
	if result := o.Handle(request); !result.OK {
		t.Fatalf("%+v", result)
	}
	for _, name := range []string{"Assembly.pdf", "notes.v2.md"} {
		if result := o.Handle(documentRequest(libraryRoot, "Anime", "Mask", name)); !result.OK {
			t.Errorf("%s: %+v", name, result)
		}
	}
	if !slices.Equal(f.documents, want) || len(f.launched)+len(f.activated)+len(f.explored)+len(f.shown) != 0 {
		t.Errorf("%+v", f)
	}
	if f.notes[0] != "Opening Read me.TXT." {
		t.Errorf("%q", f.notes)
	}
	if !slices.Contains(Kinds, protocol.KindOpenDocument) {
		t.Error("the helper does not say that it opens documents")
	}
}

// TestOnlyADocumentIsOpenedInItsDefaultProgram: the default program of a
// program is the program itself, so the end of the name decides, whatever
// the server calls the file. A page of the web is none either.
func TestOnlyADocumentIsOpenedInItsDefaultProgram(t *testing.T) {
	f := &fakes{files: map[string]bool{}}
	o := newOpener(f)
	o.MaxPerMinute = 100
	for _, name := range []string{"setup.exe", "run.bat", "run.cmd", "x.ps1", "x.vbs", "x.js", "x.lnk", "x.url", "x.scr",
		"x.html", "x.htm", "x.hta", "x.docx", "x.docm", "x.rtf", "x.desktop", "x.sh", "x.command", "x.app", "x.stl", "x.gcode",
		"readme.pdf.exe", "readme.txt.lnk", "readme", "txt", ".pdf.js", "x.pdfx", "x.md5"} {
		f.files[strings.ToLower(`\\tower\stl_lib\Anime\`+name)] = true
		for _, format := range []string{"pdf", "txt", "exe", ""} {
			request := documentRequest(libraryRoot, "Anime", name)
			request.File.Format = format
			if result := o.Handle(request); result.OK || result.Error != protocol.ErrUnsupportedFormat {
				t.Errorf("%s as %q: %+v", name, format, result)
			}
		}
	}
	// A path that turns out to end otherwise, once Windows has resolved it.
	f.files[`\\tower\stl_lib\anime\readme.pdf`] = true
	o.Files = elsewhere{f, `\\tower\stl_lib\Anime\setup.exe`}
	if result := o.Handle(documentRequest(libraryRoot, "Anime", "readme.pdf")); result.Error != protocol.ErrUnsupportedFormat {
		t.Errorf("resolved to a program: %+v", result)
	}
	if len(f.documents) != 0 || len(f.launched) != 0 || len(f.notes) != 0 {
		t.Errorf("%+v", f)
	}
}

// elsewhere resolves every path to one other.
type elsewhere struct {
	*fakes
	path string
}

func (e elsewhere) FullPath(string) (string, error) { return e.path, nil }

// TestADocumentIsHeldToTheSameChecksAsAModel: a folder, a missing file, a
// path out of the library, a print folder, a name that a program could read
// as something else, and no file named.
func TestADocumentIsHeldToTheSameChecksAsAModel(t *testing.T) {
	unsafe := "a\uff02 \uff02b.pdf"
	f := &fakes{bestFit: true, files: map[string]bool{`\\tower\stl_lib\anime\folder.pdf`: false, `\\tower\stl_lib\anime\` + unsafe: true,
		`\\tower\secret.pdf`: true, strings.ToLower(printsFolder) + `\notes.txt`: true}}
	o := printsOpener(f)
	for name, c := range map[string]struct {
		request protocol.Request
		want    string
	}{
		"a folder":             {documentRequest(libraryRoot, "Anime", "folder.pdf"), protocol.ErrNotFound},
		"a missing file":       {documentRequest(libraryRoot, "Anime", "missing.pdf"), protocol.ErrNotFound},
		"out of the library":   {documentRequest(libraryRoot, "..", "secret.pdf"), protocol.ErrOther},
		"no such library":      {documentRequest("/mnt/elsewhere", "readme.txt"), protocol.ErrNotMapped},
		"a print folder":       {documentRequest(printsRoot, "notes.txt"), protocol.ErrNotMapped},
		"an unsafe name":       {documentRequest(libraryRoot, "Anime", unsafe), protocol.ErrOther},
		"no path":              {protocol.Request{ID: "d2", Kind: protocol.KindOpenDocument, LibraryRoot: libraryRoot, File: &protocol.File{Name: "x.pdf"}}, protocol.ErrOther},
		"no file named":        {protocol.Request{ID: "d3", Kind: protocol.KindOpenDocument, LibraryRoot: libraryRoot, Path: []string{"x.pdf"}}, protocol.ErrOther},
		"another stream of it": {documentRequest(libraryRoot, "Anime", "setup.exe:x.pdf"), protocol.ErrOther},
	} {
		if result := o.Handle(c.request); result.OK || result.Error != c.want {
			t.Errorf("%s: %+v, want %s", name, result, c.want)
		}
	}
	f.files[`\\tower\stl_lib\anime\readme.md`] = true
	f.fail = errors.New("the desktop found no program that opens the file")
	if result := o.Handle(documentRequest(libraryRoot, "Anime", "readme.md")); result.Error != protocol.ErrLaunchFailed ||
		!strings.Contains(result.Detail, "no program") {
		t.Errorf("no program for it: %+v", result)
	}
	if len(f.documents) != 0 || len(f.notes) != 0 {
		t.Errorf("%+v", f)
	}
}
