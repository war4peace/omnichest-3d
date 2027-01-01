//go:build live

// Package livecheck drives the helper's own code against a running
// OmniChest 3D server (architecture.md, "The helper"). It is
// behind a build tag because it needs that server: `go test ./...`
// never runs it.
//
//	cd helper && OMNICHEST_E2E_PASSWORD=... /usr/local/go/bin/go test -tags live -v ./internal/livecheck/
//
// It plays both sides: the helper's protocol, relay and opener as they
// really are, and a browser doing what a person would do on My
// computers. The only stand-ins are the two things that need Windows -
// the launcher records what it would have started, and the paths it is
// given are read with the server's own separators.
package livecheck

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/cookiejar"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"omnichest3d/helper/internal/activity"
	"omnichest3d/helper/internal/buildinfo"
	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/printers"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/relay"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

func settings(t *testing.T) (base, user, password string) {
	t.Helper()
	base = os.Getenv("OMNICHEST_LIVE_BASE")
	if base == "" {
		// 127.0.0.1, not localhost: the server believes X-Forwarded-For
		// only from there, and localhost can resolve to ::1.
		base = "http://127.0.0.1:9791"
	}
	user = os.Getenv("OMNICHEST_LIVE_USER")
	if user == "" {
		user = "admin"
	}
	password = os.Getenv("OMNICHEST_E2E_PASSWORD")
	if password == "" {
		t.Skip("set OMNICHEST_E2E_PASSWORD (and run a server) to check against a live server")
	}
	return base, user, password
}

// --- the browser half ----------------------------------------------------

type browser struct {
	t    *testing.T
	base string
	http *http.Client
}

func newBrowser(t *testing.T, base string) *browser {
	jar, err := cookiejar.New(nil)
	if err != nil {
		t.Fatal(err)
	}
	return &browser{t: t, base: base, http: &http.Client{Jar: jar, Timeout: 30 * time.Second}}
}

var csrfPattern = regexp.MustCompile(`name="csrf_token" value="([^"]+)"`)

func (b *browser) get(path string) string {
	b.t.Helper()
	resp, err := b.http.Get(b.base + path)
	if err != nil {
		b.t.Fatalf("GET %s: %v", path, err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK {
		b.t.Fatalf("GET %s: %d", path, resp.StatusCode)
	}
	return string(body)
}

func (b *browser) token(page string) string {
	b.t.Helper()
	match := csrfPattern.FindStringSubmatch(page)
	if match == nil {
		b.t.Fatal("no CSRF token on the page")
	}
	return match[1]
}

func (b *browser) post(path string, form url.Values, headers map[string]string) (int, string) {
	b.t.Helper()
	request, err := http.NewRequest(http.MethodPost, b.base+path, strings.NewReader(form.Encode()))
	if err != nil {
		b.t.Fatal(err)
	}
	request.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	for name, value := range headers {
		request.Header.Set(name, value)
	}
	client := *b.http
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	resp, err := client.Do(request)
	if err != nil {
		b.t.Fatalf("POST %s: %v", path, err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body)
}

func (b *browser) login(user, password string) {
	b.t.Helper()
	page := b.get("/login")
	status, _ := b.post("/login", url.Values{
		"display_name": {user}, "password": {password}, "csrf_token": {b.token(page)},
	}, nil)
	if status != http.StatusSeeOther {
		b.t.Fatalf("logging in as %s answered %d", user, status)
	}
}

func (b *browser) computersToken() string {
	return b.token(b.get("/computers"))
}

// approve types the pairing code in and confirms it, as a person would.
func (b *browser) approve(code string) {
	b.t.Helper()
	typed := strings.ToLower(strings.ReplaceAll(code, "-", " "))
	status, page := b.post("/computers/pair", url.Values{
		"user_code": {typed}, "csrf_token": {b.computersToken()},
	}, nil)
	if status != http.StatusOK || !strings.Contains(page, "Pair this computer?") {
		b.t.Fatalf("typing the code answered %d", status)
	}
	status, _ = b.post("/computers/pair/confirm", url.Values{
		"user_code": {code}, "csrf_token": {b.computersToken()},
	}, nil)
	if status != http.StatusSeeOther {
		b.t.Fatalf("confirming answered %d", status)
	}
}

var (
	packPattern     = regexp.MustCompile(`href="/packs/(\d+)"`)
	downloadPattern = regexp.MustCompile(`/packs/(\d+)/download/(\d+)"`)
	statusPattern   = regexp.MustCompile(`hx-get="(/open-requests/[^"]+)"`)
)

// findModel looks for a model to open the way a person would: the pack
// list, then a pack's own page.
// models lists (pack, model) ids the way a person finds them: the packs
// list, then each pack's download links - the first ten of each.
func (b *browser) models() [][2]string {
	b.t.Helper()
	var found [][2]string
	packs := unique(packPattern.FindAllStringSubmatch(b.get("/packs"), -1))
	for _, id := range packs[:min(len(packs), 10)] {
		links := downloadPattern.FindAllStringSubmatch(b.get("/packs/"+id), -1)
		for _, link := range links[:min(len(links), 10)] {
			found = append(found, [2]string{link[1], link[2]})
		}
	}
	return found
}

func unique(matches [][]string) []string {
	seen := map[string]bool{}
	var out []string
	for _, match := range matches {
		if !seen[match[1]] {
			seen[match[1]] = true
			out = append(out, match[1])
		}
	}
	return out
}

// settle follows a status line's own poll until it stops polling.
func (b *browser) settle(page string) string {
	b.t.Helper()
	deadline := time.Now().Add(60 * time.Second)
	for time.Now().Before(deadline) {
		match := statusPattern.FindStringSubmatch(page)
		if match == nil {
			return page
		}
		time.Sleep(300 * time.Millisecond)
		page = b.getWithHTMX(match[1])
	}
	b.t.Fatal("the status line never settled")
	return page
}

func (b *browser) getWithHTMX(path string) string {
	b.t.Helper()
	request, _ := http.NewRequest(http.MethodGet, b.base+path, nil)
	request.Header.Set("HX-Request", "true")
	resp, err := b.http.Do(request)
	if err != nil {
		b.t.Fatalf("GET %s: %v", path, err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return string(body)
}

// --- the helper's stand-ins ----------------------------------------------

// recordingLauncher is the one thing that cannot be real here: this is
// not Windows, and there is no slicer to start.
type recordingLauncher struct {
	mu       sync.Mutex
	started  [][]string
	explored []string
	shown    []string
}

func (r *recordingLauncher) Launch(program string, args []string, dir string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.started = append(r.started, append([]string{program}, args...))
	return nil
}

// StartSandboxed records a Flatpak or a Snap the same way, under its id.
func (r *recordingLauncher) StartSandboxed(slicer slicers.Slicer, args, files []string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.started = append(r.started, append(append([]string{slicer.Sandbox + ":" + slicer.AppID}, args...), files...))
	return nil
}

// Activate records a Store app the same way, under its app id.
func (r *recordingLauncher) Activate(appID string, args []string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.started = append(r.started, append([]string{"app:" + appID}, args...))
	return nil
}

// OpenFolder records a folder Explorer would have been asked to show.
func (r *recordingLauncher) OpenFolder(path string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.explored = append(r.explored, path)
	return nil
}

// ShowFile records a file Explorer would have been asked to select.
func (r *recordingLauncher) ShowFile(path string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.shown = append(r.shown, path)
	return nil
}

// OpenDocument records nothing: no live check asks for a document.
func (r *recordingLauncher) OpenDocument(path string) error { return nil }

func (r *recordingLauncher) shownFiles() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string{}, r.shown...)
}

func (r *recordingLauncher) folders() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string{}, r.explored...)
}

func (r *recordingLauncher) all() [][]string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([][]string{}, r.started...)
}

// serverFiles reads the library through the server's own filesystem,
// with the backslashes the helper builds turned back into separators.
type serverFiles struct{}

func (serverFiles) FullPath(path string) (string, error) {
	return filepath.Clean(strings.ReplaceAll(path, `\`, "/")), nil
}

func (serverFiles) IsRegularFile(path string) (bool, error) {
	info, err := os.Stat(path)
	if err != nil {
		return false, err
	}
	return info.Mode().IsRegular(), nil
}

func (serverFiles) IsDirectory(path string) (bool, error) {
	info, err := os.Stat(path)
	if err != nil {
		return false, err
	}
	return info.IsDir(), nil
}

// ANSISafe has nothing to convert on Linux: every name survives.
func (serverFiles) ANSISafe(string) bool { return true }

// IsProgram: the slicer named in this test is the Windows one's.
func (serverFiles) IsProgram(path string) bool { return slicers.Runnable(path) }

type notes struct {
	mu   sync.Mutex
	seen []string
}

func (n *notes) Notify(title, text string) {
	n.mu.Lock()
	defer n.mu.Unlock()
	n.seen = append(n.seen, text)
}

func (n *notes) all() []string {
	n.mu.Lock()
	defer n.mu.Unlock()
	return append([]string{}, n.seen...)
}

type events struct{ t *testing.T }

func (e events) Connected(protocol.WaitAnswer) {}
func (e events) Unreachable(err error, in time.Duration) {
	e.t.Logf("not reachable: %v (retrying in %s)", err, in)
}
func (e events) KeyRejected() { e.t.Log("the key was rejected") }

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

// --- the check itself ----------------------------------------------------

func TestLive(t *testing.T) {
	base, user, password := settings(t)
	buildinfo.Version = "0.0.0+livecheck"
	ctx := context.Background()

	t.Log("1. hello")
	anonymous, err := protocol.New(base, "")
	if err != nil {
		t.Fatal(err)
	}
	if err := anonymous.Hello(ctx); err != nil {
		t.Fatalf("hello: %v", err)
	}

	t.Log("2. pairing, confirmed through the page")
	page := newBrowser(t, base)
	page.login(user, password)
	name := fmt.Sprintf("LIVECHECK-%d", time.Now().UnixNano()%100000)
	pairing, err := anonymous.StartPairing(ctx, name)
	if err != nil {
		t.Fatal(err)
	}
	page.approve(pairing.UserCode)
	paid, err := anonymous.PollPairing(ctx, pairing.DeviceCode)
	if err != nil || paid == nil {
		t.Fatalf("collecting the key: %v", err)
	}
	client, err := protocol.New(base, paid.APIKey)
	if err != nil {
		t.Fatal(err)
	}
	revoked := false
	defer func() {
		if !revoked {
			_ = client.Revoke(ctx)
		}
	}()
	t.Logf("   paired as %q with %s", paid.Computer.Name, paid.User.DisplayName)

	t.Log("3. whoami")
	who, err := client.WhoAmI(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if who.Computer.Name != name || len(who.Libraries()) == 0 {
		t.Fatalf("%+v", who)
	}
	root := who.Libraries()[0].Root
	t.Logf("   %d libraries, the first %s, server %s, helper it ships: %q",
		len(who.Libraries()), root, who.Server.Version, who.ShippedHelper().Version)

	t.Log("4. the printers, as the server sums them up")
	glance, err := client.Printers(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if glance.Poll <= 0 {
		t.Errorf("the server named no interval: %+v", glance)
	}
	if len(glance.States) != 6 {
		t.Errorf("the menu's states are %+v", glance.States)
	}
	for _, p := range glance.Printers {
		if p.Name == "" || !slices.ContainsFunc(glance.States, func(s protocol.PrinterState) bool { return s.Key == p.State }) {
			t.Errorf("a printer under no state: %+v", p)
		}
		// Its own front page, and nothing but: the helper opens it on a
		// click, and a path could be /printer/emergency_stop. One without
		// an address opens its page on the server, and one that is off
		// nothing.
		if web := printers.WebPage(p); web != p.WebURL || (web != "" && p.Page != "") {
			t.Errorf("%s: %q is not a front page the helper would open, or %q is one too many", p.Name, p.WebURL, p.Page)
		}
		t.Logf("   %s (%s) -> %s%s", printers.Line(p), p.State, p.WebURL, p.Page)
		// A print under way has its tooltip line, and its finish where the
		// line asks for one.
		if p.Printing {
			line := printers.Glance(p, time.Now())
			if p.Glance == "" || strings.Contains(line, "{eta}") || strings.Contains(line, "?") {
				t.Errorf("%s: a print's tooltip line %q from %q, eta %q", p.Name, line, p.Glance, p.ETA)
			}
			t.Logf("   tooltip: %s (eta %s)", line, p.ETA)
		} else if p.Glance != "" || p.ETA != "" {
			t.Errorf("%s: no print under way, yet a line %q and an eta %q", p.Name, p.Glance, p.ETA)
		}
	}
	t.Logf("   %d printer(s), next ask in %d s", len(glance.Printers), glance.Poll)

	t.Log("4b. what the server is doing, as the tray shows it")
	now, err := client.Activity(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if now.Poll != 3 && now.Poll != 30 {
		t.Errorf("the server asked to be asked again in %d s", now.Poll)
	}
	for _, task := range now.Tasks {
		// The server writes the words (an admin's key, as the live
		// check's account is): a line, its details, a glance, a page.
		if task.Line == "" || task.Glance == "" || len(task.Details) == 0 || client.PageURL(task.Page) == "" {
			t.Errorf("a task the tray could not show in full: %+v", task)
		}
		t.Logf("   %s | %s | %s -> %s", activity.Line(task), strings.Join(activity.Details(task), " | "),
			activity.Glance(task), client.PageURL(task.Page))
	}
	for _, paused := range now.Paused {
		t.Logf("   (greyed) %s", paused.Words)
	}
	for _, failed := range activity.Failed(now) {
		if failed.Line == "" || client.PageURL(failed.Page) == "" {
			t.Errorf("a failure the tray could not show in full: %+v", failed)
		}
		t.Logf("   %s -> %s", activity.Notice(failed), client.PageURL(failed.Page))
	}
	t.Logf("   tooltip: %q", activity.Tooltip(
		"OmniChest 3D helper: Connected as "+paid.User.DisplayName, printers.Glances(glance.Printers, time.Now()), now))

	t.Log("4c. a wait sent with a stamp the server no longer has answers at once")
	began := time.Now()
	stale, err := client.Wait(ctx, protocol.State{
		Helper:    protocol.HelperInfo{Version: buildinfo.Version, Platform: "windows", Kinds: opener.Kinds},
		Slicers:   []protocol.SlicerInfo{},
		Libraries: []protocol.LibraryInfo{},
		Activity:  "livecheck-stale",
	})
	if err != nil {
		t.Fatal(err)
	}
	took := time.Since(began)
	if stale.Activity == nil || *stale.Activity == "" || *stale.Activity == "livecheck-stale" {
		t.Fatalf("the wait carried no stamp of what is running: %+v", stale.Activity)
	}
	if took > 5*time.Second {
		t.Errorf("a stale stamp held the wait %s", took)
	}
	t.Logf("   answered in %s with stamp %s", took.Round(time.Millisecond), *stale.Activity)

	t.Log("5. the library samples are real folders")
	samples, err := client.LibrarySamples(ctx, root)
	if err != nil {
		t.Fatal(err)
	}
	if len(samples.Samples) == 0 {
		t.Fatal("the server offered no sample folders")
	}
	for _, sample := range samples.Samples {
		path := filepath.Join(append([]string{samples.LibraryRoot}, sample...)...)
		if info, err := os.Stat(path); err != nil || !info.IsDir() {
			t.Errorf("sample %v is not a folder here: %v", sample, err)
		}
	}
	t.Logf("   %d samples, all present", len(samples.Samples))

	t.Log("   and the download folder's files, on an admin's computer, are waiting in it")
	if downloads := who.Server.Downloads; downloads == nil {
		t.Error("an admin's computer was not told of the download folder")
	} else if waiting, err := client.DownloadsSamples(ctx); err != nil || waiting.LibraryRoot != downloads.Root {
		t.Errorf("%+v, %v", waiting, err)
	} else {
		for _, sample := range waiting.Samples {
			if _, err := os.Lstat(filepath.Join(append([]string{waiting.LibraryRoot}, sample...)...)); err != nil {
				t.Errorf("sample %v is not in the download folder: %v", sample, err)
			}
		}
		t.Logf("   %d files of %s, on %q", len(waiting.Samples), downloads.Root, downloads.Share)
	}

	t.Log("   and the print folders' files are in them")
	for _, folder := range who.Server.Prints {
		printed, err := client.PrintsSamples(ctx, folder.Root)
		if err != nil || printed.LibraryRoot != folder.Root {
			t.Errorf("%+v, %v", printed, err)
			continue
		}
		for _, sample := range printed.Samples {
			if _, err := os.Lstat(filepath.Join(append([]string{printed.LibraryRoot}, sample...)...)); err != nil {
				t.Errorf("sample %v is not in the print folder: %v", sample, err)
			}
		}
		t.Logf("   %d files of %s, on %q", len(printed.Samples), folder.Root, folder.Share)
	}

	t.Log("6. the relay, with the real wait loop")
	launcher := &recordingLauncher{}
	told := &notes{}
	list := []slicers.Slicer{{
		ID: "prusaslicer", Name: "PrusaSlicer", Version: "2.9.6",
		Program:      `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe`,
		Args:         []string{"--single-instance"},
		Formats:      []string{"stl", "3mf", "obj", "step", "stp", "amf"},
		Technologies: []string{slicers.FDM}, Enabled: true,
	}}
	open := &opener.Opener{
		Slicers: func() []slicers.Slicer { return list },
		// Every library, each at its own server path: the check runs on
		// the server, where the server's paths are the local ones.
		Libraries: func() []opener.Library {
			var all []opener.Library
			for _, l := range who.Libraries() {
				all = append(all, opener.Library{ServerRoot: l.Root, Local: l.Root})
			}
			return all
		},
		Files:    serverFiles{},
		Launcher: launcher,
		Notifier: told,
	}
	state := func() protocol.State {
		return protocol.State{
			Helper:    protocol.HelperInfo{Version: buildinfo.Version, Platform: "livecheck", Kinds: opener.Kinds},
			Slicers:   []protocol.SlicerInfo{{ID: "prusaslicer", Name: "PrusaSlicer", Version: "2.9.6", Technologies: []string{"fdm"}, Formats: list[0].Formats}},
			Libraries: libraryInfos(who.Libraries()),
		}
	}
	loopCtx, stopLoop := context.WithCancel(ctx)
	loop := relay.New(func() *protocol.Client { return client }, state, open, events{t})
	done := make(chan struct{})
	go func() { loop.Run(loopCtx); close(done) }()
	defer func() {
		stopLoop()
		<-done
	}()

	eventually(t, "the page to show this computer as running", func() bool {
		return strings.Contains(page.get("/computers"), name)
	})
	computers := page.get("/computers")
	if !strings.Contains(computers, "PrusaSlicer 2.9.6") {
		t.Error("the page does not list the slicer this helper reported")
	}

	t.Log("7. identify")
	id := regexp.MustCompile(`id="computer-(\d+)-name"[^>]*>\s*<form[^>]*>\s*<input[^>]*>\s*<input[^>]*value="` + regexp.QuoteMeta(name) + `"`).FindStringSubmatch(computers)
	if id == nil {
		t.Fatal("this computer's row was not found on the page")
	}
	status, body := page.post("/computers/"+id[1]+"/identify", url.Values{"csrf_token": {page.computersToken()}}, map[string]string{"HX-Request": "true"})
	if status != http.StatusOK {
		t.Fatalf("identify answered %d", status)
	}
	if final := page.settle(body); !strings.Contains(final, "answered") {
		t.Fatalf("identify: %s", final)
	}
	if len(told.all()) == 0 {
		t.Error("identify showed no message on this computer")
	}

	t.Log("8. opening a real model")
	// The first model PrusaSlicer reads: a .lys or a .chitubox is refused
	// before anything is queued, and the next one is tried, as the fake
	// helper's e2e does.
	var pack, model string
	for _, candidate := range page.models() {
		status, body = page.post(fmt.Sprintf("/packs/%s/open/%s", candidate[0], candidate[1]),
			url.Values{"slicer": {"prusaslicer"}, "csrf_token": {page.computersToken()}},
			map[string]string{"HX-Request": "true"})
		if status != http.StatusOK {
			t.Fatalf("the open answered %d: %s", status, body)
		}
		if !strings.Contains(body, "does not open") {
			pack, model = candidate[0], candidate[1]
			break
		}
	}
	if pack == "" {
		t.Fatal("no model on the first packs could be opened in PrusaSlicer")
	}
	t.Logf("   pack %s, model %s", pack, model)
	final := page.settle(body)
	if !strings.Contains(final, "Opened") {
		t.Fatalf("the status line says: %s", final)
	}
	started := launcher.all()
	if len(started) != 1 {
		t.Fatalf("%d programs were started", len(started))
	}
	command := started[0]
	if command[1] != "--single-instance" {
		t.Errorf("Cura and PrusaSlicer are always started with --single-instance: %v", command)
	}
	opened := strings.ReplaceAll(command[len(command)-1], `\`, "/")
	if !underALibrary(opened, who.Libraries()) {
		t.Errorf("%q is in none of the server's libraries", opened)
	}
	if info, err := os.Stat(opened); err != nil || !info.Mode().IsRegular() {
		t.Errorf("the file the helper would have opened is not there: %v", err)
	}
	t.Logf("   would have opened %s", opened)

	t.Log("9. opening the same pack's folder")
	status, body = page.post(fmt.Sprintf("/packs/%s/open-folder", pack),
		url.Values{"csrf_token": {page.computersToken()}},
		map[string]string{"HX-Request": "true"})
	if status != http.StatusOK {
		t.Fatalf("open folder answered %d: %s", status, body)
	}
	if final := page.settle(body); !strings.Contains(final, " in Explorer on ") {
		t.Fatalf("the status line says: %s", final)
	}
	folders := launcher.folders()
	if len(folders) != 1 {
		t.Fatalf("%d folders were shown", len(folders))
	}
	folder := strings.ReplaceAll(folders[0], `\`, "/")
	if !underALibrary(folder, who.Libraries()) {
		t.Errorf("%q is in none of the server's libraries", folder)
	}
	if info, err := os.Stat(folder); err != nil || !info.IsDir() {
		t.Errorf("the folder the helper would have shown is not there: %v", err)
	}
	if !winpath.Under(opened, folder) {
		t.Errorf("the folder %q is not the pack holding the model %q", folder, opened)
	}
	t.Logf("   would have shown %s", folder)

	t.Log("9b. showing the same model's file in its folder")
	status, body = page.post(fmt.Sprintf("/packs/%s/show/%s", pack, model),
		url.Values{"csrf_token": {page.computersToken()}},
		map[string]string{"HX-Request": "true"})
	if status != http.StatusOK {
		t.Fatalf("its folder answered %d: %s", status, body)
	}
	if final := page.settle(body); !strings.Contains(final, "Opened the folder of") {
		t.Fatalf("the status line says: %s", final)
	}
	if shown := launcher.shownFiles(); len(shown) != 1 || strings.ReplaceAll(shown[0], `\`, "/") != opened {
		t.Fatalf("shown %q, where the model opened was %q", shown, opened)
	}
	t.Logf("   would have selected %s", opened)

	t.Log("10. opening several of one pack's models in one launch")
	// A pack with at least two models PrusaSlicer reads, asked the way the
	// pack page's bar asks: the menu, fetched with the ticked ids, lists
	// the slicers that open every one of them.
	byPack := map[string][]string{}
	var order []string
	for _, candidate := range page.models() {
		if byPack[candidate[0]] == nil {
			order = append(order, candidate[0])
		}
		byPack[candidate[0]] = append(byPack[candidate[0]], candidate[1])
	}
	var several []string
	var severalPack string
	for _, p := range order {
		var ids []string
		for _, id := range byPack[p] {
			menu := page.getWithHTMX(fmt.Sprintf("/packs/%s/open-menu?ids=%s", p, id))
			if strings.Contains(menu, `value="prusaslicer"`) {
				ids = append(ids, id)
			}
			if len(ids) == 3 {
				break
			}
		}
		if len(ids) >= 2 {
			several, severalPack = ids, p
			break
		}
	}
	if several == nil {
		t.Fatal("no pack among the first ones has two models PrusaSlicer reads")
	}
	status, body = page.post(fmt.Sprintf("/packs/%s/open-selected", severalPack),
		url.Values{"ids": several, "slicer": {"prusaslicer"}, "csrf_token": {page.computersToken()}},
		map[string]string{"HX-Request": "true"})
	if status != http.StatusOK {
		t.Fatalf("open selected answered %d: %s", status, body)
	}
	if final := page.settle(body); !strings.Contains(final, fmt.Sprintf("Opened %d models in PrusaSlicer", len(several))) {
		t.Fatalf("the status line says: %s", final)
	}
	started = launcher.all()
	if len(started) != 2 {
		t.Fatalf("%d programs were started in all; a selection is one launch", len(started))
	}
	command = started[1]
	if command[1] != "--single-instance" || len(command) != 2+len(several) {
		t.Fatalf("one launch with every path: %q", command)
	}
	for _, arg := range command[2:] {
		path := strings.ReplaceAll(arg, `\`, "/")
		if !underALibrary(path, who.Libraries()) {
			t.Errorf("%q is in none of the server's libraries", path)
		}
		if info, err := os.Stat(path); err != nil || !info.Mode().IsRegular() {
			t.Errorf("a file the helper would have opened is not there: %v", err)
		}
	}
	t.Logf("   pack %s: would have opened %d models in one launch", severalPack, len(several))

	t.Log("11. revoking itself")
	if err := client.Revoke(ctx); err != nil {
		t.Fatal(err)
	}
	revoked = true
	if _, err := client.WhoAmI(ctx); err == nil {
		t.Error("the key still works after revoking")
	}
	if strings.Contains(page.get("/computers"), name) {
		t.Error("the computer is still on the page")
	}

	t.Log("PASSED")
}

// libraryInfos is a folder for every library, as the wait reports them.
// underALibrary is whether `path` is in one of the server's libraries:
// the packs the check opens may be in any of them.
func underALibrary(path string, libraries []protocol.ServerLibrary) bool {
	for _, l := range libraries {
		if winpath.Under(path, l.Root) {
			return true
		}
	}
	return false
}

func libraryInfos(libraries []protocol.ServerLibrary) []protocol.LibraryInfo {
	infos := make([]protocol.LibraryInfo, 0, len(libraries))
	for _, l := range libraries {
		root := l.Root
		infos = append(infos, protocol.LibraryInfo{Root: &root})
	}
	return infos
}
