package activity

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"omnichest3d/helper/internal/protocol"
)

func serve(t *testing.T, handler http.HandlerFunc) *protocol.Client {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	client, err := protocol.New(srv.URL, "omnichest_secret")
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func answer(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

// running is what an admin's key reads with the thumbnails drawn in
// Models and an import of stl_lib counting, as the server writes it.
var running = map[string]any{
	"tasks": []any{
		map[string]any{
			"kind": "thumbnail_backfill", "words": "Drawing thumbnails in Models", "share": 0.607,
			"line": "Drawing thumbnails in Models: 60%",
			"details": []string{
				"6,812 of 11,231 models",
				"2 hours, 10 minutes left based on the last 30 minutes of work",
			},
			"glance": "Thumbnails · Models 60%", "page": "/admin/import?library=2",
		},
		map[string]any{
			"kind": "library_import", "words": "Importing stl_lib: reading packs", "share": nil,
			"line": "Importing stl_lib: reading packs", "details": []string{"Counting what there is to do"},
			"glance": "Import · stl_lib", "page": "/admin/import?library=1",
		},
	},
	"paused":   []any{},
	"finished": []any{},
	"poll":     3,
}

func TestAnAnswerIsKeptAndPacesTheNextAsk(t *testing.T) {
	client := serve(t, func(w http.ResponseWriter, r *http.Request) { answer(w, 200, running) })
	watch := New(func() *protocol.Client { return client }, nil)
	var told []bool
	watch.OnAnswer = func(_ protocol.Activity, ok bool) { told = append(told, ok) }

	if next := watch.Once(context.Background()); next != 3*time.Second {
		t.Errorf("the next ask is in %s, not the 3 s the server asked for", next)
	}
	got := watch.Current()
	if len(got.Tasks) != 2 || Line(got.Tasks[0]) != "Drawing thumbnails in Models: 60%" || !Busy(got) {
		t.Fatalf("%+v", got)
	}
	if len(told) != 1 || !told[0] {
		t.Errorf("the tray was told %v", told)
	}
}

// TestAFailedAskForgetsTheLastAnswer: a line minutes old would say 60%
// about a task that has finished, and the icon would stay marked.
func TestAFailedAskForgetsTheLastAnswer(t *testing.T) {
	var down atomic.Bool
	client := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if down.Load() {
			answer(w, 503, map[string]any{"detail": "stopping"})
			return
		}
		answer(w, 200, running)
	})
	watch := New(func() *protocol.Client { return client }, nil)
	var last []bool
	watch.OnAnswer = func(_ protocol.Activity, ok bool) { last = append(last, ok) }
	watch.Once(context.Background())

	down.Store(true)
	if next := watch.Once(context.Background()); next != AfterFailure {
		t.Errorf("after a failure the next ask is in %s", next)
	}
	if got := watch.Current(); Busy(got) || len(got.Tasks) != 0 {
		t.Fatalf("still showing %+v", got)
	}
	if last[len(last)-1] {
		t.Error("a failed ask was handed on as an answer")
	}

	down.Store(false)
	watch.Once(context.Background())
	if len(watch.Current().Tasks) != 2 {
		t.Fatal("the tasks did not come back with the server")
	}
}

func TestAnOlderServerIsAskedRarely(t *testing.T) {
	client := serve(t, func(w http.ResponseWriter, r *http.Request) {
		answer(w, 404, map[string]any{"detail": "Not Found"})
	})
	watch := New(func() *protocol.Client { return client }, nil)
	if next := watch.Once(context.Background()); next != NotOffered {
		t.Errorf("a server without the call is asked again in %s", next)
	}
	if Busy(watch.Current()) {
		t.Error("an older server has no tasks to show")
	}
}

func TestWithoutAKeyNothingIsAsked(t *testing.T) {
	var asked atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked.Add(1)
		answer(w, 200, running)
	}))
	t.Cleanup(srv.Close)
	unpaired, _ := protocol.New(srv.URL, "")

	for _, client := range []*protocol.Client{nil, unpaired} {
		watch := New(func() *protocol.Client { return client }, nil)
		if next := watch.Once(context.Background()); next != Unpaired {
			t.Errorf("unpaired, the next ask is in %s", next)
		}
	}
	if asked.Load() != 0 {
		t.Error("a helper without a key asked the server")
	}
}

func TestANudgeAsksAtOnce(t *testing.T) {
	var asked atomic.Int32
	client := serve(t, func(w http.ResponseWriter, r *http.Request) {
		asked.Add(1)
		answer(w, 200, map[string]any{"tasks": []any{}, "poll": 30})
	})
	watch := New(func() *protocol.Client { return client }, nil)
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	go watch.Run(ctx)
	deadline := time.Now().Add(5 * time.Second)
	for asked.Load() < 1 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	watch.Nudge()
	for asked.Load() < 2 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if asked.Load() < 2 {
		t.Fatal("a nudge did not ask again before the 30 s the server asked for")
	}
}

func TestThePollIsKeptWithinBounds(t *testing.T) {
	for seconds, want := range map[int]time.Duration{
		0: DefaultPoll, -5: DefaultPoll, 1: MinPoll, 3: 3 * time.Second, 30: 30 * time.Second, 86400: MaxPoll,
	} {
		if got := Interval(seconds); got != want {
			t.Errorf("Interval(%d) = %s, want %s", seconds, got, want)
		}
	}
}

// --- what the tray makes of an answer -------------------------------------

func TestAServerFromBeforeTheTraysWordsIsShownByItsWords(t *testing.T) {
	old := protocol.Task{Kind: "junk_looking", Words: "Checking for junk in Models"}
	if Line(old) != "Checking for junk in Models" || Glance(old) != "Checking for junk in Models" || len(Details(old)) != 0 {
		t.Errorf("%q %q %v", Line(old), Glance(old), Details(old))
	}
}

func TestTheServersWordsCannotActOnTheMenu(t *testing.T) {
	task := protocol.Task{
		Line:    "Drawing\tthumbnails\x00 in\r\nModels",
		Glance:  "Thumbnails Models",
		Details: []string{"6,812\nof 11,231", "\x00", ""},
	}
	if Line(task) != "Drawing thumbnails in Models" || Glance(task) != "Thumbnails Models" {
		t.Errorf("%q %q", Line(task), Glance(task))
	}
	if d := Details(task); len(d) != 1 || d[0] != "6,812 of 11,231" {
		t.Errorf("%q", d)
	}
}

func TestTheTooltipNamesEachTask(t *testing.T) {
	var a protocol.Activity
	if err := json.Unmarshal(mustJSON(t, running), &a); err != nil {
		t.Fatal(err)
	}
	got := Tooltip("OmniChest 3D helper: Connected as editor", nil, a)
	want := "OmniChest 3D helper: Connected as editor\nThumbnails · Models 60%\nImport · stl_lib"
	if got != want {
		t.Errorf("%q", got)
	}
	if Tooltip("OmniChest 3D helper: Connected", nil, protocol.Activity{}) != "OmniChest 3D helper: Connected" {
		t.Error("with nothing running the tooltip is the helper's line alone")
	}
}

// TestTheTooltipFitsWindowsAndCountsWhatItLeftOut: Windows shows 127
// UTF-16 units of a tooltip and cuts the rest mid-word, so the lines
// that do not fit become "+N more".
func TestTheTooltipFitsWindowsAndCountsWhatItLeftOut(t *testing.T) {
	head := "OmniChest 3D helper: Connected as editor"
	var a protocol.Activity
	for _, g := range []string{
		"Thumbnails · Models 61%", "Import · stl_lib 12%", "Junk · Models 40%",
		"Check · Models 3%", "Covers 90%", "Reconcile 1%",
	} {
		a.Tasks = append(a.Tasks, protocol.Task{Glance: g})
	}
	got := Tooltip(head, nil, a)
	if units(got) > TooltipLimit {
		t.Fatalf("%d units: %q", units(got), got)
	}
	want := head + "\nThumbnails · Models 61%\nImport · stl_lib 12%\nJunk · Models 40%\n+3 more"
	if got != want {
		t.Errorf("%q", got)
	}
	// Characters outside the BMP count twice, as Windows counts them.
	if units("🐉") != 2 || units("·") != 1 {
		t.Error("units counts UTF-16 units")
	}
	if long := strings.Repeat("x", 200); Tooltip(long, nil, a) != long {
		t.Error("a helper line too long alone is left for Windows to cut")
	}
}

func TestAFailureIsToldOnceAndForgottenWhenTheServerNoLongerListsIt(t *testing.T) {
	failed := protocol.FinishedTask{
		Kind: "reconcile", Words: "Matching the library to its folders", Outcome: "failed",
		At: "2026-11-18T07:00:00+00:00", Lines: []string{"The share is gone.", "More."},
		Line: "Matching the library to its folders failed", Page: "/admin/pipeline",
	}
	finished := protocol.FinishedTask{Kind: "cover_backfill", Outcome: "finished", At: "2026-11-18T06:00:00+00:00"}
	a := protocol.Activity{Finished: []protocol.FinishedTask{failed, finished}}

	news, keep := News(nil, a)
	if len(news) != 1 || news[0].Kind != "reconcile" || len(keep) != 1 {
		t.Fatalf("%+v %v", news, keep)
	}
	if Notice(news[0]) != "Matching the library to its folders failed: The share is gone." {
		t.Errorf("%q", Notice(news[0]))
	}
	// Listed again: not news.
	if again, kept := News(keep, a); len(again) != 0 || len(kept) != 1 {
		t.Errorf("told twice: %+v", again)
	}
	// The slot ran again and failed again: news.
	later := failed
	later.At = "2026-11-18T09:00:00+00:00"
	if again, _ := News(keep, protocol.Activity{Finished: []protocol.FinishedTask{later}}); len(again) != 1 {
		t.Error("a second failure of the same job was not told")
	}
	// The server no longer lists it: forgotten.
	if _, kept := News(keep, protocol.Activity{}); len(kept) != 0 {
		t.Errorf("kept %v", kept)
	}
}

func TestAFailureFromAnOlderServerIsStillNamed(t *testing.T) {
	f := protocol.FinishedTask{Words: "Drawing pack covers", Outcome: "failed"}
	if FailedLine(f) != "Drawing pack covers failed" || Notice(f) != "Drawing pack covers failed" {
		t.Errorf("%q %q", FailedLine(f), Notice(f))
	}
}

func mustJSON(t *testing.T, v any) []byte {
	t.Helper()
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestAWaitsStampSaysWhetherWhatRunsHasChanged(t *testing.T) {
	stamp := func(s string) protocol.WaitAnswer { return protocol.WaitAnswer{Activity: &s} }

	if got, changed := Changed("", stamp("a1")); got != "a1" || !changed {
		t.Errorf("the first stamp: %q %v", got, changed)
	}
	if got, changed := Changed("a1", stamp("a1")); got != "a1" || changed {
		t.Errorf("the same stamp: %q %v", got, changed)
	}
	if got, changed := Changed("a1", stamp("b2")); got != "b2" || !changed {
		t.Errorf("a task started or ended: %q %v", got, changed)
	}
	// A server from before the stamp: nothing said, nothing changed, and
	// the last one kept.
	if got, changed := Changed("a1", protocol.WaitAnswer{}); got != "a1" || changed {
		t.Errorf("an older server: %q %v", got, changed)
	}
}

// TestThePrintsComeFirstAndShareTheRoom: a print under way has a time it
// ends at, so its line is the one kept when the tooltip runs out of
// room.
func TestThePrintsComeFirstAndShareTheRoom(t *testing.T) {
	head := "OmniChest 3D helper: Connected as editor"
	a := protocol.Activity{Tasks: []protocol.Task{
		{Glance: "Thumbnails · Models 61%"}, {Glance: "Import · stl_lib 12%"},
	}}
	prints := []string{"V-Core 3 500 · 43% · ETA 18:05", "V-MiniON · paused at 12%"}

	got := Tooltip(head, prints, a)

	want := head + "\nV-Core 3 500 · 43% · ETA 18:05\nV-MiniON · paused at 12%\n+2 more"
	if got != want || units(got) > TooltipLimit {
		t.Errorf("%d units: %q", units(got), got)
	}
	if got := Tooltip("OmniChest 3D helper: Connected", prints[:1], protocol.Activity{}); got !=
		"OmniChest 3D helper: Connected\nV-Core 3 500 · 43% · ETA 18:05" {
		t.Errorf("%q", got)
	}
}

// TestAWarningsMomentIsWrittenInThisComputersClock: the server sends the
// moment Spoolman stopped answering in UTC and leaves "{since}" where it
// goes, as it does a print's finish.
func TestAWarningsMomentIsWrittenInThisComputersClock(t *testing.T) {
	bucharest := time.FixedZone("EET", 2*60*60)
	evening := time.Date(2026, 12, 4, 19, 0, 0, 0, bucharest)
	w := protocol.Warning{
		Key: "spoolman", Line: "Spoolman has not answered since {since}.", Since: "2026-12-04T12:02:00+00:00",
		Page: "/filaments",
	}
	if got := WarningLine(w, evening); got != "Spoolman has not answered since 14:02." {
		t.Errorf("%q", got)
	}
	w.Since = "2026-12-03T21:30:00Z"
	if got := WarningLine(w, evening); got != "Spoolman has not answered since 03-Dec, 23:30." {
		t.Errorf("another day: %q", got)
	}
	whole := protocol.Warning{Key: "other", Line: "The backups share is gone."}
	if got := WarningLine(whole, evening); got != "The backups share is gone." {
		t.Errorf("no moment: %q", got)
	}
	tab := protocol.Warning{Key: "other", Line: "A\tline\nbroken"}
	if got := WarningLine(tab, evening); strings.ContainsAny(got, "\t\n") {
		t.Errorf("the server's words acted on the menu: %q", got)
	}
	a := protocol.Activity{Warnings: []protocol.Warning{whole, {Key: "empty"}}}
	if !Warned(a) || strings.Join(WarningLines(a, evening), "|") != "The backups share is gone." {
		t.Errorf("%v", WarningLines(a, evening))
	}
	if Warned(protocol.Activity{}) {
		t.Error("warned with no warning")
	}
}

// TestANoticeIsToldOnceAndMarksNothing: a library that is ready is told
// once a computer, and forgotten once the server lists it no more.
func TestANoticeIsToldOnceAndMarksNothing(t *testing.T) {
	ready := protocol.Notice{Key: "ready:3:2026-12-24T12:00:00Z", Line: "“Toys”\nis ready: 2 packs.", Page: "/admin/libraries?library=3"}
	a := protocol.Activity{Notices: []protocol.Notice{ready, {Key: "empty"}}}

	news, keep := NoticeNews(nil, a)
	if len(news) != 1 || len(keep) != 1 || strings.Contains(news[0].Line, "\n") {
		t.Fatalf("%+v %v", news, keep)
	}
	if again, kept := NoticeNews(keep, a); len(again) != 0 || len(kept) != 1 {
		t.Errorf("told twice: %+v", again)
	}
	if _, kept := NoticeNews(keep, protocol.Activity{}); len(kept) != 0 {
		t.Errorf("kept %v", kept)
	}
	if Warned(a) || Busy(a) || len(Failed(a)) != 0 {
		t.Error("a notice marked the icon")
	}
}

// TestAWarningMarkedToBeToldIsToldOnce: Spoolman's sends none; one that
// does is told once a computer, kept as the failures are, and told again
// only when it goes and comes back.
func TestAWarningMarkedToBeToldIsToldOnce(t *testing.T) {
	quiet := protocol.Warning{Key: "spoolman", Line: "Spoolman has not answered since {since}.", Since: "2026-12-04T12:02:00Z"}
	loud := protocol.Warning{Key: "share", Line: "The share is gone.", Since: "2026-12-04T13:00:00Z", Notify: true}
	a := protocol.Activity{Warnings: []protocol.Warning{quiet, loud}}

	news, keep := WarningNews(nil, a)
	if len(news) != 1 || news[0].Key != "share" || len(keep) != 1 {
		t.Fatalf("%+v %v", news, keep)
	}
	if again, kept := WarningNews(keep, a); len(again) != 0 || len(kept) != 1 {
		t.Errorf("told twice: %+v", again)
	}
	back := loud
	back.Since = "2026-12-04T15:00:00Z"
	if again, _ := WarningNews(keep, protocol.Activity{Warnings: []protocol.Warning{back}}); len(again) != 1 {
		t.Error("a warning that went and came back was not told")
	}
	if _, kept := WarningNews(keep, protocol.Activity{}); len(kept) != 0 {
		t.Errorf("kept %v", kept)
	}
}
