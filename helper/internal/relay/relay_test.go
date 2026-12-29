package relay

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"omnichest3d/helper/internal/protocol"
)

type events struct {
	mu          sync.Mutex
	connected   int
	unreachable []time.Duration
	rejected    int
}

func (e *events) Connected(protocol.WaitAnswer) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.connected++
}

func (e *events) Unreachable(err error, retryIn time.Duration) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.unreachable = append(e.unreachable, retryIn)
}

func (e *events) KeyRejected() {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.rejected++
}

func (e *events) counts() (int, int, []time.Duration) {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.connected, e.rejected, append([]time.Duration{}, e.unreachable...)
}

type handler struct {
	mu       sync.Mutex
	handled  []protocol.Request
	result   protocol.Result
	handling chan struct{}
}

func (h *handler) Handle(r protocol.Request) protocol.Result {
	h.mu.Lock()
	h.handled = append(h.handled, r)
	h.mu.Unlock()
	if h.handling != nil {
		h.handling <- struct{}{}
	}
	return h.result
}

func (h *handler) seen() []protocol.Request {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]protocol.Request{}, h.handled...)
}

// testServer answers waits from a script and records the results it is told.
type testServer struct {
	mu       sync.Mutex
	waits    int
	states   []protocol.State
	results  map[string]protocol.Result
	answer   func(wait int) (int, any)
	released chan struct{}
}

func newServer(t *testing.T, answer func(wait int) (int, any)) (*httptest.Server, *testServer) {
	rec := &testServer{results: map[string]protocol.Result{}, answer: answer}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/api/helper/v1/wait":
			var state protocol.State
			_ = json.NewDecoder(r.Body).Decode(&state)
			rec.mu.Lock()
			rec.waits++
			wait := rec.waits
			rec.states = append(rec.states, state)
			rec.mu.Unlock()
			status, body := rec.answer(wait)
			w.Header().Set("Content-Type", "application/json")
			if status == 503 {
				w.Header().Set("Retry-After", "7")
			}
			if status == 401 {
				w.Header().Set("WWW-Authenticate", "Bearer")
			}
			w.WriteHeader(status)
			_ = json.NewEncoder(w).Encode(body)
		case len(r.URL.Path) > 26 && r.URL.Path[:26] == "/api/helper/v1/requests/r-":
			var result protocol.Result
			_ = json.NewDecoder(r.Body).Decode(&result)
			id := r.URL.Path[24 : len(r.URL.Path)-len("/result")]
			rec.mu.Lock()
			rec.results[id] = result
			rec.mu.Unlock()
			w.WriteHeader(204)
		default:
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(srv.Close)
	return srv, rec
}

func (s *testServer) resultFor(id string) (protocol.Result, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	r, ok := s.results[id]
	return r, ok
}

func (s *testServer) sentStates() []protocol.State {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]protocol.State{}, s.states...)
}

func emptyAnswer() map[string]any {
	return map[string]any{"requests": []any{}, "wait": 25}
}

func oneOpen(id string) map[string]any {
	return map[string]any{
		"requests": []any{map[string]any{
			"id": id, "kind": "open", "slicer": "prusaslicer",
			"model":        map[string]any{"id": 1, "pack_id": 1, "name": "Base 2.stl", "format": "stl"},
			"library_root": "/mnt/lib", "path": []string{"Anime", "Base 2.stl"},
		}},
		"wait": 25,
	}
}

func runLoop(t *testing.T, srv *httptest.Server, h *handler, e *events, state func() protocol.State) (*Loop, func()) {
	t.Helper()
	client, err := protocol.New(srv.URL, "omnichest_key")
	if err != nil {
		t.Fatal(err)
	}
	if state == nil {
		state = func() protocol.State { return protocol.State{} }
	}
	loop := New(func() *protocol.Client { return client }, state, h, e)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { loop.Run(ctx); close(done) }()
	return loop, func() {
		cancel()
		<-done
	}
}

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func TestARequestIsHandledAndReported(t *testing.T) {
	srv, rec := newServer(t, func(wait int) (int, any) {
		if wait == 1 {
			return 200, oneOpen("r-1")
		}
		return 200, emptyAnswer()
	})
	h := &handler{result: protocol.Result{OK: true}}
	e := &events{}
	_, stop := runLoop(t, srv, h, e, nil)
	defer stop()

	eventually(t, "the result to reach the server", func() bool {
		_, ok := rec.resultFor("r-1")
		return ok
	})
	if got := h.seen(); len(got) != 1 || got[0].Model.Name != "Base 2.stl" {
		t.Fatalf("%+v", got)
	}
	result, _ := rec.resultFor("r-1")
	if !result.OK {
		t.Fatalf("%+v", result)
	}
	connected, _, _ := e.counts()
	if connected == 0 {
		t.Error("the tray should have been told the helper is connected")
	}
}

func TestTheNextWaitStartsWhileAModelIsStillOpening(t *testing.T) {
	srv, rec := newServer(t, func(wait int) (int, any) {
		if wait == 1 {
			return 200, oneOpen("r-1")
		}
		return 200, emptyAnswer()
	})
	h := &handler{result: protocol.Result{OK: true}, handling: make(chan struct{})}
	_, stop := runLoop(t, srv, h, &events{}, nil)
	defer stop()

	<-h.handling // the handler is now busy
	eventually(t, "a second wait while the first request is still being handled", func() bool {
		rec.mu.Lock()
		defer rec.mu.Unlock()
		return rec.waits >= 2
	})
}

func TestAFailureIsReportedToo(t *testing.T) {
	srv, rec := newServer(t, func(wait int) (int, any) {
		if wait == 1 {
			return 200, oneOpen("r-2")
		}
		return 200, emptyAnswer()
	})
	h := &handler{result: protocol.Failed(protocol.ErrNotFound, `\\tower\x.stl`)}
	_, stop := runLoop(t, srv, h, &events{}, nil)
	defer stop()

	eventually(t, "the failure to reach the server", func() bool {
		_, ok := rec.resultFor("r-2")
		return ok
	})
	result, _ := rec.resultFor("r-2")
	if result.OK || result.Error != protocol.ErrNotFound || result.Detail == "" {
		t.Fatalf("%+v", result)
	}
}

func TestAnUnreachableServerIsRetriedWithBackoff(t *testing.T) {
	old := Backoff
	Backoff = []time.Duration{time.Millisecond, 2 * time.Millisecond}
	defer func() { Backoff = old }()

	srv, _ := newServer(t, func(wait int) (int, any) {
		if wait < 3 {
			return 500, map[string]any{"detail": "boom"}
		}
		return 200, emptyAnswer()
	})
	e := &events{}
	_, stop := runLoop(t, srv, &handler{}, e, nil)
	defer stop()

	eventually(t, "the loop to recover", func() bool {
		connected, _, _ := e.counts()
		return connected > 0
	})
	_, _, delays := e.counts()
	if len(delays) < 2 || delays[0] != time.Millisecond || delays[1] != 2*time.Millisecond {
		t.Fatalf("%v", delays)
	}
}

func TestAStoppingServerIsGivenTheTimeItAsksFor(t *testing.T) {
	srv, _ := newServer(t, func(wait int) (int, any) {
		return 503, map[string]any{"detail": "The server is stopping."}
	})
	e := &events{}
	_, stop := runLoop(t, srv, &handler{}, e, nil)
	defer stop()

	eventually(t, "the 503 to be noticed", func() bool {
		_, _, delays := e.counts()
		return len(delays) > 0
	})
	_, _, delays := e.counts()
	if delays[0] != 7*time.Second {
		t.Fatalf("Retry-After should be honoured, got %v", delays[0])
	}
}

func TestARejectedKeyStopsTheLoopUntilItIsPairedAgain(t *testing.T) {
	srv, rec := newServer(t, func(wait int) (int, any) {
		return 401, map[string]any{"detail": "A valid helper API key is required."}
	})
	e := &events{}
	_, stop := runLoop(t, srv, &handler{}, e, nil)
	defer stop()

	eventually(t, "the key to be given up", func() bool {
		_, rejected, _ := e.counts()
		return rejected > 0
	})
	time.Sleep(50 * time.Millisecond)
	rec.mu.Lock()
	waits := rec.waits
	rec.mu.Unlock()
	if waits > 2 {
		t.Fatalf("a rejected key should not be tried over and over: %d waits", waits)
	}
	_, rejected, _ := e.counts()
	if rejected != 1 {
		t.Fatalf("the tray should be told once, got %d", rejected)
	}
}

func TestNudgeSendsTheNewStateAtOnce(t *testing.T) {
	release := make(chan struct{})
	var once sync.Once
	srv, rec := newServer(t, func(wait int) (int, any) {
		if wait == 1 {
			// Hold the first wait open, the way the real server does.
			<-release
		}
		return 200, emptyAnswer()
	})
	var mu sync.Mutex
	slicers := []protocol.SlicerInfo{}
	state := func() protocol.State {
		mu.Lock()
		defer mu.Unlock()
		return protocol.State{Slicers: slicers}
	}
	loop, stop := runLoop(t, srv, &handler{}, &events{}, state)
	defer func() {
		once.Do(func() { close(release) })
		stop()
	}()

	eventually(t, "the first wait", func() bool {
		rec.mu.Lock()
		defer rec.mu.Unlock()
		return rec.waits == 1
	})
	mu.Lock()
	slicers = []protocol.SlicerInfo{{ID: "cura", Name: "UltiMaker Cura"}}
	mu.Unlock()
	loop.Nudge()

	eventually(t, "a new wait carrying the new slicer list", func() bool {
		for _, sent := range rec.sentStates() {
			if len(sent.Slicers) == 1 && sent.Slicers[0].ID == "cura" {
				return true
			}
		}
		return false
	})
	once.Do(func() { close(release) })
}

func TestAnUnpairedHelperDoesNotCallTheServer(t *testing.T) {
	srv, rec := newServer(t, func(wait int) (int, any) { return 200, emptyAnswer() })
	loop := New(func() *protocol.Client { return nil }, func() protocol.State { return protocol.State{} }, &handler{}, &events{})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { loop.Run(ctx); close(done) }()
	time.Sleep(50 * time.Millisecond)
	cancel()
	<-done
	rec.mu.Lock()
	defer rec.mu.Unlock()
	if rec.waits != 0 {
		t.Fatalf("%d waits without a key", rec.waits)
	}
	_ = srv
}

func TestAServerThatAnswersAtOnceIsNotAskedAgainAtOnce(t *testing.T) {
	// Only errors were backed off, so a wait that answered immediately
	// with nothing in it looped straight into the next one - 20,256 waits
	// in two seconds against this same server. The API answers exactly
	// this "when a newer wait replaced this one", so two helpers on one
	// key were enough to do it for real.
	srv, rec := newServer(t, func(wait int) (int, any) { return 200, emptyAnswer() })
	_, stop := runLoop(t, srv, &handler{}, &events{}, nil)
	defer stop()

	time.Sleep(2 * time.Second)

	rec.mu.Lock()
	waits := rec.waits
	rec.mu.Unlock()
	if waits > 3 {
		t.Fatalf("a server answering at once was asked %d times in 2s", waits)
	}
	if waits == 0 {
		t.Fatal("the loop should still be waiting on the server")
	}
}

func TestAStreakOfInstantAnswersBacksFurtherOff(t *testing.T) {
	// Five in a row is a server that is not going to stop on its own.
	old, oldLong := FastFloor, FastFloorLong
	FastFloor, FastFloorLong = 10*time.Millisecond, 400*time.Millisecond
	defer func() { FastFloor, FastFloorLong = old, oldLong }()

	srv, rec := newServer(t, func(wait int) (int, any) { return 200, emptyAnswer() })
	_, stop := runLoop(t, srv, &handler{}, &events{}, nil)
	defer stop()

	eventually(t, "the streak to be reached", func() bool {
		rec.mu.Lock()
		defer rec.mu.Unlock()
		return rec.waits >= FastEmptyStreak
	})
	time.Sleep(200 * time.Millisecond)
	rec.mu.Lock()
	waits := rec.waits
	rec.mu.Unlock()
	if waits > FastEmptyStreak+1 {
		t.Fatalf("the long floor should have taken over, got %d waits", waits)
	}
}

func TestANudgeStillCutsTheFloorShort(t *testing.T) {
	// The floor delays nothing a person is waiting for: a new key,
	// library folder or slicer list ends it at once.
	srv, rec := newServer(t, func(wait int) (int, any) { return 200, emptyAnswer() })
	loop, stop := runLoop(t, srv, &handler{}, &events{}, nil)
	defer stop()

	eventually(t, "the first wait", func() bool {
		rec.mu.Lock()
		defer rec.mu.Unlock()
		return rec.waits >= 1
	})
	loop.Nudge()

	eventually(t, "a second wait before the floor would have allowed it", func() bool {
		rec.mu.Lock()
		defer rec.mu.Unlock()
		return rec.waits >= 2
	})
}

func TestAClientWithNoKeyNeverReachesTheServer(t *testing.T) {
	// The shape rebuildClient produces for a key that belongs to another
	// server (config.KeyFor): a client for this address, with no key.
	// Nothing may go to it - the point of the item is that the key was
	// being POSTed to whatever address was typed next.
	srv, rec := newServer(t, func(wait int) (int, any) { return 200, emptyAnswer() })
	client, err := protocol.New(srv.URL, "")
	if err != nil {
		t.Fatal(err)
	}
	loop := New(func() *protocol.Client { return client }, func() protocol.State { return protocol.State{} },
		&handler{}, &events{})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { loop.Run(ctx); close(done) }()
	time.Sleep(100 * time.Millisecond)
	cancel()
	<-done

	rec.mu.Lock()
	defer rec.mu.Unlock()
	if rec.waits != 0 {
		t.Fatalf("%d waits sent with no key", rec.waits)
	}
}
