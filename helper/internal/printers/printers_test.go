package printers

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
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

var twoPrinters = map[string]any{
	"printers": []any{
		map[string]any{"id": 2, "name": "V-MiniON", "online": true, "summary": "Idle · nozzle 26 °C · bed 25 °C"},
		map[string]any{"id": 1, "name": "VCore 3 500", "online": true, "summary": "Printing 83% · nozzle 215/215 °C · bed 60/60 °C"},
	},
	"poll": 10,
}

func TestAnAnswerIsKeptAndPacesTheNextAsk(t *testing.T) {
	client := serve(t, func(w http.ResponseWriter, r *http.Request) { answer(w, 200, twoPrinters) })
	watch := New(func() *protocol.Client { return client }, nil)

	if next := watch.Once(context.Background()); next != 10*time.Second {
		t.Errorf("the next ask is in %s, not the 10 s the server asked for", next)
	}
	got := watch.Current()
	if len(got) != 2 || Line(got[0]) != "V-MiniON: Idle · nozzle 26 °C · bed 25 °C" ||
		Line(got[1]) != "VCore 3 500: Printing 83% · nozzle 215/215 °C · bed 60/60 °C" {
		t.Fatalf("%+v", got)
	}
}

// TestAFailedAskForgetsTheLastAnswer: a line minutes old would say
// "Printing" about a print that has finished.
func TestAFailedAskForgetsTheLastAnswer(t *testing.T) {
	var down atomic.Bool
	client := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if down.Load() {
			answer(w, 503, map[string]any{"detail": "stopping"})
			return
		}
		answer(w, 200, twoPrinters)
	})
	watch := New(func() *protocol.Client { return client }, nil)
	watch.Once(context.Background())

	down.Store(true)
	if next := watch.Once(context.Background()); next != AfterFailure {
		t.Errorf("after a failure the next ask is in %s", next)
	}
	if got := watch.Current(); len(got) != 0 {
		t.Fatalf("still showing %+v", got)
	}

	down.Store(false)
	watch.Once(context.Background())
	if len(watch.Current()) != 2 {
		t.Fatal("the printers did not come back with the server")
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
	if len(watch.Current()) != 0 {
		t.Error("an older server has no printers to show")
	}
}

func TestWithoutAKeyNothingIsAsked(t *testing.T) {
	var asked atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked.Add(1)
		answer(w, 200, twoPrinters)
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
		answer(w, 200, map[string]any{"printers": []any{}, "poll": 300})
	})
	watch := New(func() *protocol.Client { return client }, nil)
	ctx, stop := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { watch.Run(ctx); close(done) }()
	defer func() { stop(); <-done }()

	waitFor(t, func() bool { return asked.Load() == 1 })
	watch.Nudge()
	waitFor(t, func() bool { return asked.Load() == 2 })
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("timed out")
}

func TestTheServerSetsThePaceWithinBounds(t *testing.T) {
	for seconds, want := range map[int]time.Duration{
		0:      DefaultPoll,
		-3:     DefaultPoll,
		1:      MinPoll,
		10:     10 * time.Second,
		300:    5 * time.Minute,
		999999: MaxPoll,
	} {
		if got := Interval(seconds); got != want {
			t.Errorf("Interval(%d) = %s, want %s", seconds, got, want)
		}
	}
}

// TestALineCannotReshapeTheMenu: a tab starts a second column in a
// Windows menu, and a name is whatever an admin typed.
func TestALineCannotReshapeTheMenu(t *testing.T) {
	got := Line(protocol.Printer{Name: "V-Core\t3\r\n500 ", Summary: "Idle · nozzle 26 °C"})
	if got != "V-Core 3 500: Idle · nozzle 26 °C" {
		t.Errorf("%q", got)
	}
}

// TestOnlyAFrontPageIsEverOpened: a plain GET to /printer/emergency_stop
// stops the printer, so whatever the server sends, a click opens the root.
func TestOnlyAFrontPageIsEverOpened(t *testing.T) {
	for sent, want := range map[string]string{
		"http://core_3_wired.home/":                       "http://core_3_wired.home/",
		"http://core_3_wired.home":                        "http://core_3_wired.home/",
		"https://printer.lan:8443/":                       "https://printer.lan:8443/",
		"http://[fd00::76]:7125/":                         "http://[fd00::76]:7125/",
		"http://core_3_wired.home/printer/emergency_stop": "",
		"http://core_3_wired.home/?x=1":                   "",
		"http://core_3_wired.home/?":                      "",
		"http://core_3_wired.home/#frag":                  "",
		"http://pi:secret@printer.home/":                  "",
		"file:///C:/Windows/System32/calc.exe":            "",
		"javascript:alert(1)":                             "",
		"mailto:x@y":                                      "",
		"http:///":                                        "",
		"":                                                "",
	} {
		if got := WebPage(protocol.Printer{WebURL: sent}); got != want {
			t.Errorf("WebPage(%q) = %q, want %q", sent, got, want)
		}
	}
}

// --- a print's line in the tooltip ----------------

func TestAnETAIsTheTimeOnTheDayAndTheDateAfterIt(t *testing.T) {
	bucharest := time.FixedZone("EET", 2*60*60)
	evening := time.Date(2026, 11, 18, 19, 0, 0, 0, bucharest)
	for eta, want := range map[string]string{
		"2026-11-18T18:05:00Z": "20:05",         // the same day here
		"2026-11-18T22:15:00Z": "19-Nov, 00:15", // past midnight here, not in UTC
		"2026-11-20T07:30:00Z": "20-Nov, 09:30",
		"2027-01-02T10:00:00Z": "02-Jan, 12:00",
		"":                     "?",
		"tomorrow":             "?",
	} {
		if got := ETAWords(eta, evening); got != want {
			t.Errorf("ETAWords(%q) = %q, want %q", eta, got, want)
		}
	}
}

func TestAPrintsLineIsTheServersWithItsFinishFilledIn(t *testing.T) {
	at := time.Date(2026, 11, 18, 17, 0, 0, 0, time.UTC)
	printing := protocol.Printer{
		Printing: true, Glance: "V-Core 3 500 · 43% · ETA {eta}", ETA: "2026-11-18T18:05:00Z",
	}
	if got := Glance(printing, at); got != "V-Core 3 500 · 43% · ETA 18:05" {
		t.Errorf("%q", got)
	}
	tricky := protocol.Printer{Printing: true, Glance: "V-Core\t3 500\r\n· paused at 43%"}
	if got := Glance(tricky, at); got != "V-Core 3 500 · paused at 43%" {
		t.Errorf("a line from the server reshaped the tooltip: %q", got)
	}
	idle := protocol.Printer{Name: "Ender", Summary: "Idle"}
	if lines := Glances([]protocol.Printer{idle, printing}, at); len(lines) != 1 || lines[0] != "V-Core 3 500 · 43% · ETA 18:05" {
		t.Errorf("%q", lines)
	}
	if Printing([]protocol.Printer{idle}) || !Printing([]protocol.Printer{idle, printing}) {
		t.Error("Printing")
	}
	// A server from before the fields: nothing printing, nothing to show.
	var older protocol.Printer
	if err := json.Unmarshal([]byte(`{"id":1,"name":"V-Core","online":true,"summary":"Printing 43%","web_url":""}`), &older); err != nil {
		t.Fatal(err)
	}
	if older.Printing || Glances([]protocol.Printer{older}, at) != nil {
		t.Errorf("%+v", older)
	}
}

func TestEveryAnswerRedrawsTheTray(t *testing.T) {
	client := serve(t, func(w http.ResponseWriter, r *http.Request) { answer(w, 200, twoPrinters) })
	watch := New(func() *protocol.Client { return client }, nil)
	var told atomic.Int32
	watch.OnAnswer = func() { told.Add(1) }

	watch.Once(context.Background())
	unpaired := New(func() *protocol.Client { return nil }, nil)
	unpaired.OnAnswer = func() { told.Add(1) }
	unpaired.Once(context.Background())

	if told.Load() != 2 {
		t.Errorf("the tray was told %d times", told.Load())
	}
}
