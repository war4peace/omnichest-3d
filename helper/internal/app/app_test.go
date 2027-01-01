package app

// The helper driven whole, against a fake desktop and a fake server: what
// used to be Windows-only and out of reach of every test - first run,
// pairing, choosing the library, a model opened from a wait, the menu's
// clicks, a key the server stopped accepting - runs here on any machine. The
// fakes record what the helper asked of the desktop; the tests read it back.

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"omnichest3d/helper/internal/buildinfo"
	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/install"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

const (
	testKey       = "key-1"
	testRoot      = "/mnt/models"
	testLocal     = `M:\Models`
	testProgram   = `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe`
	testModelFile = `M:\Models\Pack A\part.stl`
)

// --- the fake desktop ------------------------------------------------------

type fakeTray struct {
	mu      sync.Mutex
	menu    func() []desktop.MenuItem
	clicked func()
	icon    desktop.Icon
	tip     string
	notes   []string
	clicks  []func()
	running chan struct{}
	quit    chan struct{}
	once    sync.Once
}

func (t *fakeTray) Run(title string, menu func() []desktop.MenuItem, clicked func()) error {
	t.mu.Lock()
	t.menu, t.clicked = menu, clicked
	t.mu.Unlock()
	close(t.running)
	<-t.quit
	return nil
}

func (t *fakeTray) SetState(icon desktop.Icon, tooltip string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.icon, t.tip = icon, tooltip
}

func (t *fakeTray) Notify(title, text string) { t.NotifyThen(title, text, nil) }

func (t *fakeTray) NotifyThen(title, text string, click func()) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.notes = append(t.notes, text)
	t.clicks = append(t.clicks, click)
}

// clickNote clicks the last notification holding `part`, as the desktop
// would: its own click, or Run's when it has none.
func (t *fakeTray) clickNote(tb testing.TB, part string) {
	tb.Helper()
	t.mu.Lock()
	var click func()
	found := false
	for i := len(t.notes) - 1; i >= 0; i-- {
		if strings.Contains(t.notes[i], part) {
			click, found = t.clicks[i], true
			if click == nil {
				click = t.clicked
			}
			break
		}
	}
	t.mu.Unlock()
	if !found {
		tb.Fatalf("no notification holds %q", part)
	}
	if click != nil {
		click()
	}
}

func (t *fakeTray) Quit()                     { t.once.Do(func() { close(t.quit) }) }
func (t *fakeTray) Quitting() <-chan struct{} { return t.quit }

func (t *fakeTray) state() (desktop.Icon, string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.icon, t.tip
}

func (t *fakeTray) noted(part string) bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	for _, note := range t.notes {
		if strings.Contains(note, part) {
			return true
		}
	}
	return false
}

func (t *fakeTray) noteList() []string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return slices.Clone(t.notes)
}

// items is the menu as a person opening it now would see it.
func (t *fakeTray) items() []desktop.MenuItem {
	<-t.running
	t.mu.Lock()
	menu := t.menu
	t.mu.Unlock()
	return menu()
}

// item is the menu's item starting `prefix`.
func (t *fakeTray) item(tb testing.TB, prefix string) desktop.MenuItem {
	tb.Helper()
	items := t.items()
	for _, item := range items {
		if strings.HasPrefix(item.Label, prefix) {
			return item
		}
	}
	tb.Fatalf("no menu item starting %q in %v", prefix, labels(items))
	return desktop.MenuItem{}
}

// fakeDialogs answers from a script: each kind of dialog takes the next
// answer of its own list, and one with none left is cancelled.
type fakeDialogs struct {
	mu        sync.Mutex
	asked     []string
	entries   []string
	questions []bool
	threeWay  []desktop.Answer
	asks      []desktop.Answer
	// askGate, when set, holds every Ask until it is closed or sent to:
	// a dialog a person has not answered yet.
	askGate  chan struct{}
	programs []string
	// infoClosed is told whether an InfoUntil closed by itself, its
	// context done, rather than after a wait no person would make.
	infoClosed chan bool
	// onThreeWay, when set, runs as a YesNoCancel opens, before it is
	// answered.
	onThreeWay func()
}

func (d *fakeDialogs) record(kind, text string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.asked = append(d.asked, kind+": "+text)
}

func (d *fakeDialogs) wasAsked(part string) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	for _, asked := range d.asked {
		if strings.Contains(asked, part) {
			return true
		}
	}
	return false
}

func (d *fakeDialogs) askedList() []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.asked)
}

func (d *fakeDialogs) Info(text string)    { d.record("info", text) }
func (d *fakeDialogs) Warning(text string) { d.record("warning", text) }
func (d *fakeDialogs) Error(text string)   { d.record("error", text) }

func (d *fakeDialogs) InfoUntil(ctx context.Context, text string) {
	d.record("info until", text)
	closed := false
	select {
	case <-ctx.Done():
		closed = true
	case <-time.After(10 * time.Second):
	}
	if d.infoClosed != nil {
		d.infoClosed <- closed
	}
}

func (d *fakeDialogs) Question(text string) bool {
	d.record("question", text)
	d.mu.Lock()
	defer d.mu.Unlock()
	if len(d.questions) == 0 {
		return false
	}
	answer := d.questions[0]
	d.questions = d.questions[1:]
	return answer
}

func (d *fakeDialogs) YesNoCancel(text string) desktop.Answer {
	if d.onThreeWay != nil {
		d.onThreeWay()
	}
	d.record("yes no cancel", text)
	d.mu.Lock()
	defer d.mu.Unlock()
	if len(d.threeWay) == 0 {
		return desktop.Cancelled
	}
	answer := d.threeWay[0]
	d.threeWay = d.threeWay[1:]
	return answer
}

func (d *fakeDialogs) Ask(text, ok, extra, cancel string) desktop.Answer {
	d.record("ask", text+" ["+ok+"|"+extra+"|"+cancel+"]")
	if d.askGate != nil {
		<-d.askGate
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if len(d.asks) == 0 {
		return desktop.Cancelled
	}
	answer := d.asks[0]
	d.asks = d.asks[1:]
	return answer
}

// count is how many dialogs of one kind were shown.
func (d *fakeDialogs) count(kind string) int {
	d.mu.Lock()
	defer d.mu.Unlock()
	n := 0
	for _, asked := range d.asked {
		if strings.HasPrefix(asked, kind+": ") {
			n++
		}
	}
	return n
}

func (d *fakeDialogs) Entry(prompt, text string) (string, bool) {
	d.record("entry", prompt)
	d.mu.Lock()
	defer d.mu.Unlock()
	if len(d.entries) == 0 {
		return "", false
	}
	answer := d.entries[0]
	d.entries = d.entries[1:]
	return answer, true
}

func (d *fakeDialogs) List(prompt string, items []string, chosen string) (string, bool) {
	d.record("list", prompt)
	return "", false
}

func (d *fakeDialogs) ListMultiple(prompt string, items []string, chosen []string) ([]string, bool) {
	d.record("list multiple", prompt)
	return nil, false
}

func (d *fakeDialogs) ChooseFolder(title, start string) (string, bool) {
	d.record("choose folder", title)
	return "", false
}

func (d *fakeDialogs) ChooseProgram(title string) (string, bool) {
	d.record("choose program", title)
	d.mu.Lock()
	defer d.mu.Unlock()
	if len(d.programs) == 0 {
		return "", false
	}
	answer := d.programs[0]
	d.programs = d.programs[1:]
	return answer, true
}

type launched struct {
	program string
	args    []string
}

type fakeDesktop struct {
	tray *fakeTray
	ask  *fakeDialogs

	mu        sync.Mutex
	files     map[string]bool
	launches  []launched
	urls      []string
	folders   []string
	shown     []string
	documents []string
	login     bool
	loginFor  string
	front     []bool
	quitting  func()
	found     *library.Match
	// foundAt is what SearchLibrary finds for a server's root of its own,
	// nil for nothing: the download folder (downloads_test.go).
	foundAt map[string]*library.Match

	// The share the library is on: opensShares is the platform's,
	// shareAddress and shareRoot what ShareOf says of a folder under
	// shareRoot, closed whether it is closed - every file in it missing -
	// and openShare what OpenShare does, by default opening it where it
	// was.
	opensShares  bool
	shareAddress string
	shareRoot    string
	closed       bool
	openShare    func(address string) (string, error)
	sharesOpened []string
	searchShares []string
	dirs         map[string]bool
	// mappedHosts are the servers a drive is mapped to (Windows).
	mappedHosts []string

	// A desktop that fetches its own update: updatesItself is the
	// platform's, cannotReach its words for a server not reached,
	// startUpdate what StartUpdate does, and updates the bytes of every
	// archive it was handed, read as it was.
	updatesItself bool
	cannotReach   string
	refused       desktop.Refusal
	startUpdate   func(archive string) error
	updates       [][]byte
	updatePaths   []string
}

var testPlatform = desktop.Platform{
	Name:            "testos",
	UnnamedComputer: "Test PC",
	TrayPlace:       "in the test tray",
	FolderExample:   "/srv/models",
	NotFound:        "Open the share first.",
	NotAProgram:     "is not a program",
	FileManager:     "the test file manager",
	StartAtLogin:    "Start at login",
}

func newFakeDesktop() *fakeDesktop {
	return &fakeDesktop{
		tray:  &fakeTray{running: make(chan struct{}), quit: make(chan struct{})},
		ask:   &fakeDialogs{},
		files: map[string]bool{testModelFile: true},
		found: &library.Match{Path: testLocal, Found: 2, Of: 2},
	}
}

func (d *fakeDesktop) FullPath(path string) (string, error) { return path, nil }

func (d *fakeDesktop) IsRegularFile(path string) (bool, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.closed {
		return false, fs.ErrNotExist
	}
	return d.files[path], nil
}

func (d *fakeDesktop) IsDirectory(path string) (bool, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.closed {
		return false, fs.ErrNotExist
	}
	return path == testLocal+`\Pack A` || d.dirs[path], nil
}
func (d *fakeDesktop) ANSISafe(path string) bool  { return true }
func (d *fakeDesktop) IsProgram(path string) bool { return strings.HasSuffix(path, ".exe") }

func (d *fakeDesktop) Launch(program string, args []string, dir string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.launches = append(d.launches, launched{program, args})
	return nil
}

func (d *fakeDesktop) Activate(appID string, args []string) error { return nil }
func (d *fakeDesktop) StartSandboxed(slicer slicers.Slicer, args, files []string) error {
	return nil
}

func (d *fakeDesktop) OpenFolder(path string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.folders = append(d.folders, path)
	return nil
}

func (d *fakeDesktop) ShowFile(path string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.shown = append(d.shown, path)
	return nil
}

func (d *fakeDesktop) OpenDocument(path string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.documents = append(d.documents, path)
	return nil
}

func (d *fakeDesktop) Tray() desktop.Tray       { return d.tray }
func (d *fakeDesktop) Dialogs() desktop.Dialogs { return d.ask }
func (d *fakeDesktop) Platform() desktop.Platform {
	platform := testPlatform
	platform.OpensShares = d.opensShares
	platform.UpdatesItself = d.updatesItself
	platform.CannotReach = d.cannotReach
	platform.Refused = d.refused
	return platform
}

func (d *fakeDesktop) StartUpdate(archive string) error {
	data, err := os.ReadFile(archive)
	d.mu.Lock()
	d.updates = append(d.updates, data)
	d.updatePaths = append(d.updatePaths, archive)
	start := d.startUpdate
	d.mu.Unlock()
	if err != nil {
		return err
	}
	if start != nil {
		return start(archive)
	}
	return nil
}

func (d *fakeDesktop) started() ([][]byte, []string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.updates), slices.Clone(d.updatePaths)
}
func (d *fakeDesktop) Paths() opener.Paths { return winpath.Rules{} }

func (d *fakeDesktop) OpenURL(address string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.urls = append(d.urls, address)
	return nil
}

func (d *fakeDesktop) RunsAtLogin() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.login
}

func (d *fakeDesktop) SetRunAtLogin(program string, on bool) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.login, d.loginFor = on, program
	return nil
}

func (d *fakeDesktop) SetBringToFront(on bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.front = append(d.front, on)
}

func (d *fakeDesktop) ListenForQuit(quit func()) (func(), error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.quitting = quit
	return func() {}, nil
}

func (d *fakeDesktop) FindSlicers() ([]slicers.Found, []slicers.Skipped) {
	return []slicers.Found{{RecipeID: "prusaslicer", Name: "PrusaSlicer", Version: "2.9.6", Program: testProgram, From: "test"}}, nil
}

func (d *fakeDesktop) ProgramName(program string) string { return "A slicer" }

func (d *fakeDesktop) SearchLibrary(ctx context.Context, serverRoot, share string, samples [][]string) *library.Match {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.searchShares = append(d.searchShares, share)
	if found, ok := d.foundAt[serverRoot]; ok {
		return found
	}
	return d.found
}

func (d *fakeDesktop) MappedHosts() []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.mappedHosts)
}

func (d *fakeDesktop) ShareOf(folder string) (string, string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.shareRoot != "" && strings.HasPrefix(folder, d.shareRoot) {
		return d.shareAddress, d.shareRoot
	}
	return "", ""
}

func (d *fakeDesktop) OpenShare(ctx context.Context, address string) (string, error) {
	d.mu.Lock()
	d.sharesOpened = append(d.sharesOpened, address)
	open := d.openShare
	d.mu.Unlock()
	if open != nil {
		return open(address)
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	d.closed = false
	return d.shareRoot, nil
}

func (d *fakeDesktop) opened() []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.sharesOpened)
}

func (d *fakeDesktop) CheckLibrary(ctx context.Context, folder string, samples [][]string) library.Match {
	return library.Match{Path: folder}
}

func (d *fakeDesktop) recorded() (launches []launched, urls, folders, shown []string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.launches), slices.Clone(d.urls), slices.Clone(d.folders), slices.Clone(d.shown)
}

// --- the fake server -------------------------------------------------------

type fakeServer struct {
	*httptest.Server
	mu sync.Mutex
	// states are what every wait said about this computer.
	states []protocol.State
	// pending are handed to a wait whose state has a folder for testRoot -
	// the moment a real server could have sent them - and offered again
	// if no result came back: a wait the helper ends to send new state
	// can take its answer with it (offered).
	pending []protocol.Request
	offered map[string]time.Time
	results map[string]protocol.Result
	// rejecting answers every keyed call with this API's own 401.
	rejecting bool
	revoked   int
	// shipped is the helper whoami and every wait say this server offers;
	// none when nil.
	shipped *protocol.Shipped
	// share is the share the library is on, as whoami and every wait say
	// it; none when "".
	share string
	// download is what /download sends, the helper's own update, and
	// fetches how often it was asked for, with which User-Agent.
	download []byte
	fetches  []string
	// warnings are the tool's warnings /activity lists, served only once
	// set; every wait's activity stamp names how often they were set, so a
	// change answers as the real server's does.
	warnings []protocol.Warning
	notices  []protocol.Notice
	warned   int
	// downloads is the server's download folder, as whoami and every wait
	// name it to an admin's computer, none when nil; waiting are the files
	// /downloads/samples names, and lookedIn how often it was asked.
	downloads *protocol.Downloads
	waiting   [][]string
	lookedIn  int
	// prints are the server's print folders, as whoami and every wait name
	// them; printed are the files /prints/samples names for each root, and
	// printsAsked the roots it was asked about.
	prints      []protocol.ServerLibrary
	printed     map[string][][]string
	printsAsked []string
	// unnamed lists no library in whoami or a wait, as a server answers
	// before either has, and sampled is the root each samples request
	// named.
	unnamed bool
	sampled []string
	// held, when set, keeps each whoami's answer until it is closed, and
	// asked has each whoami as it arrives.
	held  chan struct{}
	asked chan struct{}
	// stalled, when set, has /download send half the helper and then
	// nothing until the helper hangs up, and says here that it began, as a
	// network that stalls.
	stalled chan struct{}
}

func (s *fakeServer) sampledRoots() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.sampled)
}

// warn sets the warnings /activity lists, and moves the waits' stamp.
func (s *fakeServer) warn(warnings ...protocol.Warning) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.warnings, s.warned = warnings, s.warned+1
}

// notice sets the notices /activity lists, as warn does the warnings.
func (s *fakeServer) notice(notices ...protocol.Notice) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.notices, s.warned = notices, s.warned+1
}

func (s *fakeServer) stamp() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return fmt.Sprintf("warned-%d", s.warned)
}

func newFakeServer(t *testing.T) *fakeServer {
	s := &fakeServer{results: map[string]protocol.Result{}, offered: map[string]time.Time{}}
	s.Server = httptest.NewServer(http.HandlerFunc(s.serve))
	t.Cleanup(s.Close)
	return s
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func (s *fakeServer) serve(w http.ResponseWriter, r *http.Request) {
	const api = "/api/helper/v1"
	switch r.URL.Path {
	case api + "/hello":
		reply(w, 200, map[string]any{"service": "OmniChest 3D", "api": 1})
		return
	case api + "/pairings":
		reply(w, 201, map[string]any{"device_code": "dev-1", "user_code": "QRST-UVWX", "expires_in": 600, "interval": 1})
		return
	case api + "/pairings/poll":
		reply(w, 200, map[string]any{
			"status": "paired", "api_key": testKey,
			"computer": map[string]any{"id": 7, "name": "DESK"},
			"user":     map[string]any{"id": 1, "display_name": "workbench", "role": "admin"},
		})
		return
	}
	s.mu.Lock()
	rejecting := s.rejecting
	s.mu.Unlock()
	if rejecting || r.Header.Get("Authorization") != "Bearer "+testKey {
		w.Header().Set("WWW-Authenticate", "Bearer")
		reply(w, 401, map[string]any{"detail": "not a key this server issued"})
		return
	}
	s.mu.Lock()
	held, asked := s.held, s.asked
	shipped, downloads, prints := s.shipped, s.downloads, s.prints
	libraries := []map[string]string{{"root": testRoot, "label": "Models", "share": s.share}}
	if s.unnamed {
		libraries = []map[string]string{}
	}
	s.mu.Unlock()
	switch {
	case r.URL.Path == api+"/whoami":
		if held != nil {
			asked <- struct{}{}
			<-held
		}
		reply(w, 200, map[string]any{
			"computer": map[string]any{"id": 7, "name": "DESK"},
			"user":     map[string]any{"id": 1, "display_name": "workbench"},
			"server":   map[string]any{"version": "0.1.3", "libraries": libraries, "downloads": downloads, "prints": prints},
			"helper":   shipped,
		})
	case r.URL.Path == api+"/library/samples":
		s.mu.Lock()
		s.sampled = append(s.sampled, r.URL.Query().Get("root"))
		s.mu.Unlock()
		reply(w, 200, map[string]any{"library_root": testRoot, "label": "Models", "samples": [][]string{{"Pack A"}, {"Pack B"}}})
	case r.URL.Path == api+"/downloads/samples":
		s.mu.Lock()
		s.lookedIn++
		waiting := s.waiting
		s.mu.Unlock()
		reply(w, 200, map[string]any{"root": downloads.Root, "samples": waiting})
	case r.URL.Path == api+"/prints/samples":
		root := r.URL.Query().Get("root")
		s.mu.Lock()
		s.printsAsked = append(s.printsAsked, root)
		printed := s.printed[root]
		s.mu.Unlock()
		reply(w, 200, map[string]any{"root": root, "samples": printed})
	case r.URL.Path == api+"/wait":
		var state protocol.State
		_ = json.NewDecoder(r.Body).Decode(&state)
		s.mu.Lock()
		s.states = append(s.states, state)
		s.mu.Unlock()
		mapped := false
		for _, l := range state.Libraries {
			mapped = mapped || (l.Root != nil && *l.Root == testRoot)
		}
		// Held open like a real wait, until there is work or the helper
		// ends it to send new state.
		held := time.After(1500 * time.Millisecond)
		var send []protocol.Request
		for len(send) == 0 {
			if mapped {
				send = s.due(state)
			}
			select {
			case <-r.Context().Done():
				return
			case <-held:
				reply(w, 200, map[string]any{
					"requests": send, "wait": 30, "libraries": libraries, "tested_slicers": []string{}, "helper": s.shippedNow(),
					"activity": s.stamp(), "downloads": downloads, "prints": prints,
				})
				return
			case <-time.After(20 * time.Millisecond):
			}
		}
		reply(w, 200, map[string]any{
			"requests": send, "wait": 30, "libraries": libraries, "tested_slicers": []string{}, "helper": s.shippedNow(),
			"activity": s.stamp(), "downloads": downloads, "prints": prints,
		})
	case r.URL.Path == api+"/activity" && s.warningsSet():
		s.mu.Lock()
		warnings, notices := s.warnings, s.notices
		s.mu.Unlock()
		reply(w, 200, map[string]any{"tasks": []any{}, "paused": []any{}, "finished": []any{}, "warnings": warnings, "notices": notices, "poll": 30})
	case strings.HasPrefix(r.URL.Path, api+"/requests/") && strings.HasSuffix(r.URL.Path, "/result"):
		var result protocol.Result
		body, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(body, &result)
		id := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, api+"/requests/"), "/result")
		s.mu.Lock()
		s.results[id] = result
		s.mu.Unlock()
		w.WriteHeader(204)
	case r.URL.Path == api+"/download":
		s.mu.Lock()
		s.fetches = append(s.fetches, r.Header.Get("User-Agent"))
		body, stalled := s.download, s.stalled
		s.mu.Unlock()
		w.Header().Set("Content-Type", "application/zip")
		if stalled != nil {
			_, _ = w.Write(body[:len(body)/2])
			w.(http.Flusher).Flush()
			stalled <- struct{}{}
			<-r.Context().Done()
			return
		}
		_, _ = w.Write(body)
	case r.URL.Path == api+"/computer" && r.Method == http.MethodDelete:
		s.mu.Lock()
		s.revoked++
		s.mu.Unlock()
		w.WriteHeader(204)
	default:
		// The printers and the activity: a server that has neither.
		reply(w, 404, map[string]any{"detail": "not here"})
	}
}

func (s *fakeServer) warningsSet() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.warned > 0
}

// due are the requests to hand over now: never offered, or offered and
// not answered for longer than handling one takes. One for the download
// folder or a print folder goes only to a helper that said it has a
// folder for it.
func (s *fakeServer) due(state protocol.State) []protocol.Request {
	s.mu.Lock()
	defer s.mu.Unlock()
	var due []protocol.Request
	for _, r := range s.pending {
		_, answered := s.results[r.ID]
		at, offered := s.offered[r.ID]
		if r.Kind == protocol.KindOpenDownloads && state.Downloads == nil ||
			r.Kind == protocol.KindShowPrint && len(state.Prints) == 0 {
			continue
		}
		if !answered && (!offered || time.Since(at) > 2*time.Second) {
			s.offered[r.ID] = time.Now()
			due = append(due, r)
		}
	}
	return due
}

func (s *fakeServer) send(requests ...protocol.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.pending = append(s.pending, requests...)
}

func (s *fakeServer) result(id string) (protocol.Result, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	r, ok := s.results[id]
	return r, ok
}

func (s *fakeServer) lastState() (protocol.State, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.states) == 0 {
		return protocol.State{}, false
	}
	return s.states[len(s.states)-1], true
}

// --- running it --------------------------------------------------------------

type plainSecrets struct{}

func (plainSecrets) Protect(plain []byte) ([]byte, error)    { return plain, nil }
func (plainSecrets) Unprotect(sealed []byte) ([]byte, error) { return sealed, nil }

func openStore(t *testing.T) *config.Store {
	t.Helper()
	store, err := config.Open(t.TempDir(), plainSecrets{})
	if err != nil {
		t.Fatal(err)
	}
	return store
}

// pairedStore is a computer set up before: server, key and library.
func pairedStore(t *testing.T, server string) *config.Store {
	t.Helper()
	store := openStore(t)
	if err := store.SetKey(testKey); err != nil {
		t.Fatal(err)
	}
	cfg := config.Config{Server: server, KeyServer: server, Account: "workbench", ComputerName: "DESK"}
	cfg.SetLibrary(config.Library{ServerRoot: testRoot, Label: "Models", Path: testLocal})
	if err := store.Save(cfg); err != nil {
		t.Fatal(err)
	}
	return store
}

// start runs the helper until the test ends, and waits for it to stop.
func start(t *testing.T, store *config.Store, desk *fakeDesktop) {
	t.Helper()
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	done := make(chan error, 1)
	go func() { done <- Run(store, logger, desk) }()
	t.Cleanup(func() {
		desk.tray.Quit()
		select {
		case err := <-done:
			if err != nil {
				t.Errorf("the helper stopped with %v", err)
			}
		case <-time.After(10 * time.Second):
			t.Error("the helper did not stop after Quit")
		}
	})
	<-desk.tray.running
}

// eventually waits for `ok`, for as long as a slow machine could need.
func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for !ok() {
		if time.Now().After(deadline) {
			t.Fatalf("never: %s", what)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func openRequest(id string) protocol.Request {
	return protocol.Request{
		ID: id, Kind: protocol.KindOpen, Slicer: "prusaslicer",
		Model:       &protocol.Model{ID: 1, Name: "part", Format: "stl"},
		LibraryRoot: testRoot, Path: []string{"Pack A", "part.stl"},
	}
}

// --- the tests ---------------------------------------------------------------

// TestTheFirstRunSetsTheHelperUpAndAModelOpens is the whole of the first
// run: the server's address asked for, the pairing code shown and its
// window closed by itself once the key arrives, the library's folder
// found and confirmed, and then a model opened from a wait.
func TestTheFirstRunSetsTheHelperUpAndAModelOpens(t *testing.T) {
	server := newFakeServer(t)
	server.send(openRequest("r-1"))
	desk := newFakeDesktop()
	desk.ask.entries = []string{server.URL}
	desk.ask.threeWay = []desktop.Answer{desktop.Yes}
	desk.ask.infoClosed = make(chan bool, 1)
	store := openStore(t)
	start(t, store, desk)

	select {
	case closed := <-desk.ask.infoClosed:
		if !closed {
			t.Error("the pairing code's window did not close by itself once the key arrived")
		}
	case <-time.After(15 * time.Second):
		t.Fatal("the pairing code was never shown")
	}
	if !desk.ask.wasAsked("QRST-UVWX") || !desk.ask.wasAsked("the code stays in the helper's menu, in the test tray.") {
		t.Errorf("the pairing window did not show the code and where the menu is: %v", desk.ask.askedList())
	}
	eventually(t, "the model opened", func() bool { _, ok := server.result("r-1"); return ok })

	if result, _ := server.result("r-1"); !result.OK {
		t.Errorf("the open failed: %+v", result)
	}
	launches, urls, _, _ := desk.recorded()
	if len(launches) != 1 || launches[0].program != testProgram || launches[0].args[len(launches[0].args)-1] != testModelFile {
		t.Errorf("launched %+v", launches)
	}
	if !slices.Contains(urls, server.URL+"/computers") {
		t.Errorf("the Computers page was not opened for the code: %v", urls)
	}
	if !desk.ask.wasAsked("seems to see the server's library Models") {
		t.Errorf("the folder found was not offered: %v", desk.ask.askedList())
	}
	if desk.ask.wasAsked("Open the share first.") {
		t.Error("a library that was found was said not to be")
	}
	cfg, err := store.Load()
	if err != nil {
		t.Fatal(err)
	}
	if l, ok := cfg.LibraryFor(testRoot); !ok || l.Path != testLocal || cfg.Server != server.URL || store.Key() != testKey {
		t.Errorf("not saved: %+v, key %q", cfg, store.Key())
	}
	state, _ := server.lastState()
	if state.Helper.Platform != "testos" || len(state.Slicers) != 2 || state.Slicers[0].ID != "prusaslicer" ||
		state.Slicers[1].ID != "prusa-gcodeviewer" {
		t.Errorf("the wait told the server %+v", state)
	}
	if !desk.tray.noted("Opening part.stl in PrusaSlicer.") {
		t.Errorf("no notification of the open: %v", desk.tray.noteList())
	}
}

// TestRequestsReachTheDesktop: each kind of request is carried out by
// the desktop - a model opened, its folder shown with the file selected,
// a pack's folder opened, a document opened - and a model the share does
// not have is refused without starting anything.
func TestRequestsReachTheDesktop(t *testing.T) {
	server := newFakeServer(t)
	missing := openRequest("r-missing")
	missing.Path = []string{"Pack A", "gone.stl"}
	server.send(
		openRequest("r-open"),
		protocol.Request{
			ID: "r-show", Kind: protocol.KindShowFile, Model: &protocol.Model{ID: 1, Name: "part", Format: "stl"},
			LibraryRoot: testRoot, Path: []string{"Pack A", "part.stl"},
		},
		protocol.Request{
			ID: "r-folder", Kind: protocol.KindOpenFolder, Pack: &protocol.Pack{ID: 1, Name: "Pack A"},
			LibraryRoot: testRoot, Path: []string{"Pack A"},
		},
		protocol.Request{
			ID: "r-document", Kind: protocol.KindOpenDocument, File: &protocol.File{Name: "readme.txt", Format: "txt"},
			LibraryRoot: testRoot, Path: []string{"Pack A", "readme.txt"},
		},
		missing,
	)
	desk := newFakeDesktop()
	desk.files[testLocal+`\Pack A\readme.txt`] = true
	start(t, pairedStore(t, server.URL), desk)

	for _, id := range []string{"r-open", "r-show", "r-folder", "r-document", "r-missing"} {
		eventually(t, id+" answered", func() bool { _, ok := server.result(id); return ok })
	}
	for _, id := range []string{"r-open", "r-show", "r-folder", "r-document"} {
		if result, _ := server.result(id); !result.OK {
			t.Errorf("%s failed: %+v", id, result)
		}
	}
	if result, _ := server.result("r-missing"); result.OK || result.Error != protocol.ErrNotFound {
		t.Errorf("a missing model was answered %+v", result)
	}
	launches, _, folders, shown := desk.recorded()
	if len(launches) != 1 {
		t.Errorf("launched %+v", launches)
	}
	if !slices.Equal(shown, []string{testModelFile}) || !slices.Equal(folders, []string{testLocal + `\Pack A`}) {
		t.Errorf("shown %v, folders %v", shown, folders)
	}
	desk.mu.Lock()
	documents := slices.Clone(desk.documents)
	desk.mu.Unlock()
	if !slices.Equal(documents, []string{testLocal + `\Pack A\readme.txt`}) {
		t.Errorf("documents %v", documents)
	}
	// The desktop names what shows a folder: Explorer only on Windows.
	if !desk.tray.noted("Opening Pack A in the test file manager.") || !desk.tray.noted("Showing part.stl in the test file manager.") {
		t.Errorf("the notifications do not name the desktop's file manager: %v", desk.tray.noteList())
	}
	if icon, tip := desk.tray.state(); icon != desktop.IconNormal || tip != Title+": Connected as workbench" {
		t.Errorf("the tray says %v %q", icon, tip)
	}
}

// TestTheMenusClicksReachTheDesktop: the ticks and the pages, through the
// desktop, and Quit ends the helper.
func TestTheMenusClicksReachTheDesktop(t *testing.T) {
	server := newFakeServer(t)
	desk := newFakeDesktop()
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	tick := desk.tray.item(t, "Start at login")
	if tick.Checked {
		t.Fatal("ticked before it was turned on")
	}
	tick.Do()
	exe, _ := os.Executable()
	desk.mu.Lock()
	on, program := desk.login, desk.loginFor
	desk.mu.Unlock()
	if !on || program != exe {
		t.Errorf("start at login: %v for %q", on, program)
	}
	if !desk.tray.item(t, "Start at login").Checked {
		t.Error("the tick does not show what the desktop holds")
	}
	desk.tray.item(t, "Open OmniChest 3D").Do()
	desk.tray.item(t, "Open the manual").Do()
	desk.tray.item(t, "Open log folder").Do()
	_, urls, folders, _ := desk.recorded()
	if !slices.Contains(urls, server.URL+"/packs") || !slices.Contains(urls, server.URL+"/help") ||
		!slices.Equal(folders, []string{store.Dir()}) {
		t.Errorf("pages %v, folders %v", urls, folders)
	}
	for _, label := range labels(desk.tray.items()) {
		if label == "Bring opened windows to the front" || label == "Remove from this computer…" {
			t.Errorf("%q is not on this desktop", label)
		}
	}
	desk.mu.Lock()
	quitting := desk.quitting
	desk.mu.Unlock()
	if quitting == nil {
		t.Fatal("nothing listens for a newer copy's request to quit")
	}
	// A newer copy asks this one to quit, which is how an update replaces it.
	quitting()
	select {
	case <-desk.tray.Quitting():
	case <-time.After(5 * time.Second):
		t.Error("a newer copy's request to quit did not end the helper")
	}
}

// TestNothingIsWrittenOnceTheHelperHasEnded: an answer that arrives
// after the person quit, here whoami's, which the start asks for, is not
// saved. main returns as Run does, so the save would be cut short, its
// temporary file left in the settings folder; in a test it lands while
// Go empties the test's folder, and failed
// TestTheMenusClicksReachTheDesktop now and then.
func TestNothingIsWrittenOnceTheHelperHasEnded(t *testing.T) {
	server := newFakeServer(t)
	server.mu.Lock()
	server.held, server.asked = make(chan struct{}), make(chan struct{}, 8)
	server.mu.Unlock()
	release := sync.OnceFunc(func() { close(server.held) })
	t.Cleanup(release)
	desk := newFakeDesktop()
	store := pairedStore(t, server.URL)
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	done := make(chan error, 1)
	go func() { done <- Run(store, logger, desk) }()
	<-desk.tray.running
	select {
	case <-server.asked:
	case <-time.After(15 * time.Second):
		t.Fatal("the start never asked whoami")
	}
	desk.tray.Quit()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("the helper stopped with %v", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the helper did not stop after Quit")
	}
	listing := func() string {
		entries, err := os.ReadDir(store.Dir())
		if err != nil {
			t.Fatal(err)
		}
		var files []string
		for _, e := range entries {
			info, err := e.Info()
			if err != nil {
				t.Fatal(err)
			}
			files = append(files, fmt.Sprintf("%s %s", e.Name(), info.ModTime().Format(time.RFC3339Nano)))
		}
		return strings.Join(files, ", ")
	}
	before := listing()
	release()
	// Enough for the answer to reach the helper and be saved, which
	// took a few milliseconds before the fix.
	time.Sleep(500 * time.Millisecond)
	if after := listing(); after != before {
		t.Errorf("the settings folder changed after the helper ended:\n%s\nthen\n%s", before, after)
	}
}

// TestAKeyTheServerStoppedAcceptingIsForgotten: the server's own 401
// unpairs the computer, says so, and keeps the rest of its settings.
func TestAKeyTheServerStoppedAcceptingIsForgotten(t *testing.T) {
	server := newFakeServer(t)
	server.mu.Lock()
	server.rejecting = true
	server.mu.Unlock()
	desk := newFakeDesktop()
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "the key was forgotten", func() bool { return store.Key() == "" })
	eventually(t, "the person was told", func() bool { return desk.tray.noted("This computer is no longer paired.") })
	if icon, tip := desk.tray.state(); icon != desktop.IconAttention || tip != Title+": Not paired" {
		t.Errorf("the tray says %v %q", icon, tip)
	}
	if find(t, desk.tray.items(), "Pair").Label != "Pair with OmniChest 3D…" {
		t.Error("the menu does not offer pairing")
	}
	if cfg, _ := store.Load(); cfg.Server != server.URL {
		t.Errorf("the server address went with the key: %+v", cfg)
	}
}

// TestRemovingRevokesThisComputer: the removal's step asks the server that
// issued the key to forget this computer (RevokeOnRemoval), on every
// platform.
func TestRemovingRevokesThisComputer(t *testing.T) {
	server := newFakeServer(t)
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	if !RevokeOnRemoval(pairedStore(t, server.URL), logger) {
		t.Error("said this computer is still listed")
	}
	server.mu.Lock()
	revoked := server.revoked
	server.mu.Unlock()
	if revoked != 1 {
		t.Errorf("revoked %d times", revoked)
	}
	if RevokeOnRemoval(openStore(t), logger) {
		t.Error("a computer never paired was said to be off a server's list")
	}
}

// TestTheManualOpensBeforeTheHelperIsPaired: pairing is what a new user
// looks up, and the manual needs no key.
func TestTheManualOpensBeforeTheHelperIsPaired(t *testing.T) {
	server := newFakeServer(t)
	store := openStore(t)
	if err := store.Save(config.Config{Server: server.URL}); err != nil {
		t.Fatal(err)
	}
	desk := newFakeDesktop()
	start(t, store, desk)

	desk.tray.item(t, "Open the manual").Do()
	if _, urls, _, _ := desk.recorded(); !slices.Contains(urls, server.URL+"/help") {
		t.Errorf("pages %v", urls)
	}
}

// TestAKeyFromBeforeKeyServerIsStamped: a computer paired before the
// helper recorded which server issued its key has its key stamped with
// the server in its file, and goes on connected. The stamp is saved,
// and saving must not nudge a relay not yet made.
func TestAKeyFromBeforeKeyServerIsStamped(t *testing.T) {
	server := newFakeServer(t)
	store := openStore(t)
	if err := store.SetKey(testKey); err != nil {
		t.Fatal(err)
	}
	old := config.Config{Server: server.URL, Account: "workbench"}
	old.SetLibrary(config.Library{ServerRoot: testRoot, Label: "Models", Path: testLocal})
	if err := store.Save(old); err != nil {
		t.Fatal(err)
	}
	desk := newFakeDesktop()
	start(t, store, desk)

	eventually(t, "connected", func() bool {
		_, tip := desk.tray.state()
		return tip == Title+": Connected as workbench"
	})
	if cfg, _ := store.Load(); cfg.KeyServer != server.URL || store.Key() != testKey {
		t.Errorf("not stamped: %+v, key %q", cfg, store.Key())
	}
}

// TestALibraryNotFoundSaysWhatToDo: when no folder holds the library,
// the question before the folder picker says what the desktop would have
// the person do so it is found next time - on Linux, open the share
// first - and the picker is still offered.
func TestALibraryNotFoundSaysWhatToDo(t *testing.T) {
	server := newFakeServer(t)
	desk := newFakeDesktop()
	desk.found = nil
	start(t, pairedStore(t, server.URL), desk)

	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the folder asked for", func() bool { return desk.ask.wasAsked("Choose the folder where") })
	if !desk.ask.wasAsked("Open the share first.\n\nFor example /srv/models.") {
		t.Errorf("the question does not say what to do: %v", desk.ask.askedList())
	}
	if roots := server.sampledRoots(); len(roots) == 0 || slices.ContainsFunc(roots, func(r string) bool { return r != testRoot }) {
		t.Errorf("the samples were not asked for by the library's root: %q", roots)
	}
}

// TestALibraryLineBeforeTheServerNamesOneAsksTheServerNothing: the menu's
// one "Library folder" line, before the server has named a library, says
// so - a server no longer answers for its default library unasked.
func TestALibraryLineBeforeTheServerNamesOneAsksTheServerNothing(t *testing.T) {
	server := newFakeServer(t)
	server.unnamed = true
	store := openStore(t)
	if err := store.SetKey(testKey); err != nil {
		t.Fatal(err)
	}
	if err := store.Save(config.Config{Server: server.URL, KeyServer: server.URL, Account: "workbench", ComputerName: "DESK"}); err != nil {
		t.Fatal(err)
	}
	desk := newFakeDesktop()
	start(t, store, desk)

	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the warning", func() bool {
		return desk.ask.wasAsked("warning: The server has not named its libraries yet.")
	})
	if roots := server.sampledRoots(); len(roots) != 0 {
		t.Errorf("samples asked for: %q", roots)
	}
}

// TestAddingAFileThatIsNotAProgramStopsAtOnce: Add a slicer asks the
// desktop whether the chosen file is a program before it asks anything
// more - on Linux an AppImage a browser saved is not allowed to run until
// its Properties say so.
func TestAddingAFileThatIsNotAProgramStopsAtOnce(t *testing.T) {
	server := newFakeServer(t)
	desk := newFakeDesktop()
	desk.ask.programs = []string{"/home/u/Downloads/Lychee.AppImage"}
	start(t, pairedStore(t, server.URL), desk)

	var add desktop.MenuItem
	for _, item := range desk.tray.item(t, "Slicers").Children {
		if item.Label == "Add a slicer…" {
			add = item
		}
	}
	if add.Do == nil {
		t.Fatal("no Add a slicer…")
	}
	add.Do()
	eventually(t, "the refusal", func() bool {
		return desk.tray.noted("Lychee.AppImage is not a program, so it was not added.")
	})
	if desk.ask.wasAsked("What is this slicer called?") {
		t.Errorf("it asked on: %v", desk.ask.askedList())
	}
}

// shippedNow is the helper this server offers as a wait answers, which a
// test may change while the helper waits.
func (s *fakeServer) shippedNow() *protocol.Shipped {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.shipped
}

func (s *fakeServer) ship(version, builtAt string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.shipped = &protocol.Shipped{Version: version, BuiltAt: builtAt}
}

func (s *fakeServer) waits() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.states)
}

func updateNotes(desk *fakeDesktop) []string {
	var found []string
	for _, note := range desk.tray.noteList() {
		if strings.HasPrefix(note, "An update to the helper is available") {
			found = append(found, note)
		}
	}
	return found
}

// TestARebuildIsHeardWithinAWaitAndToldOnce: a helper left running
// hears of a new build from the next wait, not at its next start, and
// is told once, in a notification, with the menu's line until it is
// installed. Its wait says when it was built, for the server's rule.
func TestARebuildIsHeardWithinAWaitAndToldOnce(t *testing.T) {
	server := newFakeServer(t)
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	start(t, store, desk)
	eventually(t, "a wait", func() bool { return server.waits() > 0 })
	if notes := updateNotes(desk); len(notes) != 0 {
		t.Fatalf("told of an update the server does not offer: %v", notes)
	}

	server.ship("0.1.1+abc", "2026-11-24T08:00:00Z")
	eventually(t, "the menu's line", func() bool {
		for _, item := range desk.tray.items() {
			if item.Label == "Update available (0.1.1+abc)" {
				return true
			}
		}
		return false
	})
	eventually(t, "the notification", func() bool { return len(updateNotes(desk)) > 0 })
	seen := server.waits()
	eventually(t, "two more waits", func() bool { return server.waits() >= seen+2 })
	want := []string{"An update to the helper is available (0.1.1+abc). Click here to get it from the Computers page."}
	if notes := updateNotes(desk); !slices.Equal(notes, want) {
		t.Errorf("told %v", notes)
	}
	if cfg, _ := store.Load(); cfg.NotifiedUpdate != "0.1.1+abc" {
		t.Errorf("not remembered: %q", cfg.NotifiedUpdate)
	}
	server.mu.Lock()
	sent := server.states[len(server.states)-1].Helper
	server.mu.Unlock()
	if sent.BuiltAt != buildinfo.BuildTime || sent.Version != buildinfo.Version {
		t.Errorf("the wait said %+v", sent)
	}

	// Another build is told in its turn.
	server.ship("0.1.1+def", "2026-11-25T08:00:00Z")
	eventually(t, "the next build told", func() bool { return len(updateNotes(desk)) == 2 })
}

// TestAnUpdateKeepsTheYellowDotUntilThisIsThatBuild: the notification
// goes, the dot stays, beside a task's, until the helper is the build
// offered.
func TestAnUpdateKeepsTheYellowDotUntilThisIsThatBuild(t *testing.T) {
	server := newFakeServer(t)
	desk := newFakeDesktop()
	start(t, pairedStore(t, server.URL), desk)
	eventually(t, "a wait", func() bool { return server.waits() > 0 })
	if icon, _ := desk.tray.state(); icon != desktop.IconNormal {
		t.Fatalf("a mark before any update: %v", icon)
	}

	server.ship("0.1.1+abc", "2026-11-24T08:00:00Z")
	eventually(t, "the dot and the line", func() bool {
		icon, tip := desk.tray.state()
		return icon == desktop.IconWarning && tip == Title+": Connected as workbench\nUpdate available (0.1.1+abc)"
	})
	eventually(t, "the notification", func() bool { return len(updateNotes(desk)) > 0 })
	seen := server.waits()
	eventually(t, "two more waits", func() bool { return server.waits() >= seen+2 })
	if icon, _ := desk.tray.state(); icon != desktop.IconWarning {
		t.Errorf("the dot went with the notification: %v", icon)
	}

	// This helper is the build offered now, as once it is installed.
	server.ship(buildinfo.Version, buildinfo.BuildTime)
	eventually(t, "the dot gone", func() bool {
		icon, tip := desk.tray.state()
		return icon == desktop.IconNormal && tip == Title+": Connected as workbench"
	})
}

// TestAnUpdateToldIsNotToldAgainAfterARestart: the build told is kept,
// so a start, which asks whoami at once, does not say it again; the
// menu still offers it.
func TestAnUpdateToldIsNotToldAgainAfterARestart(t *testing.T) {
	server := newFakeServer(t)
	server.ship("0.1.1+abc", "2026-11-24T08:00:00Z")
	store := pairedStore(t, server.URL)
	cfg, _ := store.Load()
	cfg.NotifiedUpdate = "0.1.1+abc"
	if err := store.Save(cfg); err != nil {
		t.Fatal(err)
	}
	desk := newFakeDesktop()
	start(t, store, desk)

	eventually(t, "two waits", func() bool { return server.waits() >= 2 })
	if desk.tray.item(t, "Update available").Label != "Update available (0.1.1+abc)" {
		t.Error("the menu does not offer the update")
	}
	if notes := updateNotes(desk); len(notes) != 0 {
		t.Errorf("told again: %v", notes)
	}
}

// TestOnlyANewerBuildIsAnUpdate: by the installer's rule, the version
// and then the build time; an old server, which sends no time, offers
// any other build.
func TestOnlyANewerBuildIsAnUpdate(t *testing.T) {
	mine := install.Build{Version: "0.1.1+mine", Time: time.Date(2026, 11, 24, 8, 0, 0, 0, time.UTC)}
	for _, c := range []struct {
		offered protocol.Shipped
		update  string
	}{
		{protocol.Shipped{}, ""},
		{protocol.Shipped{Version: "0.1.1+mine", BuiltAt: "2026-11-24T08:00:00Z"}, ""},
		{protocol.Shipped{Version: "0.1.0+old", BuiltAt: "2026-11-25T08:00:00Z"}, ""},
		{protocol.Shipped{Version: "0.1.1+old", BuiltAt: "2026-11-23T08:00:00Z"}, ""},
		{protocol.Shipped{Version: "0.1.1+same", BuiltAt: "2026-11-24T08:00:00Z"}, ""},
		{protocol.Shipped{Version: "0.1.1+new", BuiltAt: "2026-11-25T08:00:00Z"}, "0.1.1+new"},
		{protocol.Shipped{Version: "0.1.2+new", BuiltAt: "2026-11-20T08:00:00Z"}, "0.1.2+new"},
		{protocol.Shipped{Version: "0.1.1+other"}, "0.1.1+other"},
	} {
		if got := newerOffered(c.offered, mine); got != c.update {
			t.Errorf("offered %+v: %q, want %q", c.offered, got, c.update)
		}
	}
}

// TestAWaitsBuildOutranksWhoamis: whoami's at the start, until a wait
// says, and a wait that says nothing (an old server) leaves it.
func TestAWaitsBuildOutranksWhoamis(t *testing.T) {
	a := &App{}
	a.who.Helper = &protocol.Shipped{Version: "9.0.0+who"}
	if got := a.updateAvailable(); got != "9.0.0+who" {
		t.Errorf("whoami's: %q", got)
	}
	a.offered = &protocol.Shipped{Version: "9.0.1+wait"}
	if got := a.updateAvailable(); got != "9.0.1+wait" {
		t.Errorf("the wait's: %q", got)
	}
	a.offered = &protocol.Shipped{}
	if got := a.updateAvailable(); got != "" {
		t.Errorf("a server that offers none since: %q", got)
	}
}

// TestALibraryThatIsReadyIsToldOnce: its notification opens its page,
// the icon stays as it was, and what was told is kept in the settings
// until the server lists it no more.
func TestALibraryThatIsReadyIsToldOnce(t *testing.T) {
	server := newFakeServer(t)
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	start(t, store, desk)
	eventually(t, "a wait", func() bool { return server.waits() > 0 })

	const line = "“Toys” is ready: 2 packs, 5 models."
	ready := protocol.Notice{Key: "ready:3:2026-12-24T12:00:00Z", Line: line, Page: "/admin/libraries?library=3"}
	server.notice(ready)
	told := func() (n int) {
		desk.tray.mu.Lock()
		defer desk.tray.mu.Unlock()
		for _, note := range desk.tray.notes {
			if strings.Contains(note, line) {
				n++
			}
		}
		return n
	}
	eventually(t, "the notification", func() bool { return told() > 0 })
	server.notice(ready)
	seen := server.waits()
	eventually(t, "two more waits", func() bool { return server.waits() >= seen+2 })
	if n := told(); n != 1 {
		t.Errorf("told %d times", n)
	}
	if icon, _ := desk.tray.state(); icon != desktop.IconNormal {
		t.Errorf("the icon is %v", icon)
	}
	desk.tray.clickNote(t, line)
	eventually(t, "its page opened", func() bool {
		_, urls, _, _ := desk.recorded()
		return len(urls) > 0 && urls[len(urls)-1] == server.URL+"/admin/libraries?library=3"
	})
	server.notice()
	eventually(t, "the notice forgotten", func() bool {
		cfg, _ := store.Load()
		return len(cfg.SeenNotices) == 0
	})
}

// TestAWarningShowsItsDotAndLineAndIsToldOnceIfItAsks: the
// warning reaches the tray on the
// activity answer, which the wait's changed stamp asks for at once; a
// warning marked to be told is told once, its click opening its page,
// and kept in the settings; and the dot goes with the warning.
func TestAWarningShowsItsDotAndLineAndIsToldOnceIfItAsks(t *testing.T) {
	server := newFakeServer(t)
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	start(t, store, desk)
	eventually(t, "a wait", func() bool { return server.waits() > 0 })

	warnings := []protocol.Warning{
		{Key: "spoolman", Line: "Spoolman has not answered since {since}.", Since: "2026-12-04T12:02:00Z", Page: "/filaments"},
		{Key: "share", Line: "The share is gone.", Since: "2026-12-04T12:05:00Z", Page: "/admin/settings", Notify: true},
	}
	server.warn(warnings...)
	eventually(t, "the yellow dot", func() bool {
		icon, tip := desk.tray.state()
		return icon == desktop.IconWarning && strings.Contains(tip, "\nSpoolman has not answered since ")
	})
	if top := desk.tray.items()[0]; !strings.HasPrefix(top.Label, "Spoolman has not answered since ") {
		t.Errorf("the warning is not the menu's top line: %v", labels(desk.tray.items()))
	}
	told := func() []string {
		desk.tray.mu.Lock()
		defer desk.tray.mu.Unlock()
		var found []string
		for _, note := range desk.tray.notes {
			if strings.Contains(note, "has not answered") || strings.Contains(note, "share is gone") {
				found = append(found, note)
			}
		}
		return found
	}
	eventually(t, "the notification", func() bool { return len(told()) > 0 })

	// Asked again, as a moved stamp makes it: not told twice.
	server.warn(warnings...)
	seen := server.waits()
	eventually(t, "two more waits", func() bool { return server.waits() >= seen+2 })
	if notes := told(); !slices.Equal(notes, []string{"The share is gone."}) {
		t.Errorf("told %v", notes)
	}
	if cfg, _ := store.Load(); !slices.Equal(cfg.SeenWarnings, []string{"share|2026-12-04T12:05:00Z"}) {
		t.Errorf("kept %v", cfg.SeenWarnings)
	}
	desk.tray.clickNote(t, "The share is gone.")
	eventually(t, "its page opened", func() bool {
		_, urls, _, _ := desk.recorded()
		return len(urls) > 0 && urls[len(urls)-1] == server.URL+"/admin/settings"
	})

	server.warn()
	eventually(t, "the dot gone", func() bool {
		icon, tip := desk.tray.state()
		return icon == desktop.IconNormal && !strings.Contains(tip, "Spoolman")
	})
	eventually(t, "the warning forgotten", func() bool {
		cfg, _ := store.Load()
		return len(cfg.SeenWarnings) == 0
	})
}
