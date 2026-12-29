// Package relay keeps the long poll going (architecture.md, "The helper
// relay"): one wait after another, with the helper's current state as
// the body, handing whatever comes back to the opener and reporting what
// happened.
package relay

import (
	"context"
	"errors"
	"sync"
	"time"

	"omnichest3d/helper/internal/protocol"
)

// Handler carries out one request. The opener is the real one.
type Handler interface {
	Handle(protocol.Request) protocol.Result
}

// Events are for the tray: the loop itself never shows anything.
type Events interface {
	// Connected is called after each wait that answered.
	Connected(answer protocol.WaitAnswer)
	// Unreachable is called when the server did not answer, with how
	// long the loop will wait before trying again.
	Unreachable(err error, retryIn time.Duration)
	// KeyRejected is called when this API refused the key: revoked,
	// re-paired elsewhere, or its account deleted.
	KeyRejected()
}

// Backoff is how long the loop waits after each failed attempt.
var Backoff = []time.Duration{time.Second, 2 * time.Second, 5 * time.Second, 10 * time.Second, 30 * time.Second, time.Minute}

// The floor under a wait that answers at once with nothing in it. Only
// errors used to be backed off: a successful wait looped straight into
// the next one, so a server that answered immediately was asked again
// immediately - 20,256 waits in two seconds, measured against an
// httptest server answering {"requests":[],"wait":25}.
//
// That is not hypothetical. The API answers 200 with no requests "when
// a newer wait replaced this one" (architecture.md, "The helper
// relay"), so three waiters on one key ping-pong at network speed; a
// proxy answering a wait from cache does it alone.
//
// A pause here delays nothing, because a nudge cuts it short - which is
// what carries a new key, library folder or slicer list to the server
// at once. Vars rather than constants so a test can shorten them.
var (
	// FastWait is what counts as "answered at once". A real wait is
	// held open for the `wait` seconds the server names, 25 of them.
	FastWait = time.Second
	// FastFloor is the pause after such an answer, and FastFloorLong
	// after FastEmptyStreak of them in a row - a server that is doing
	// this is not going to stop on its own.
	FastFloor     = time.Second
	FastFloorLong = 5 * time.Second
)

// FastEmptyStreak is how many fast empty answers in a row it takes to
// move from FastFloor to FastFloorLong.
const FastEmptyStreak = 5

// reportTimeout caps how long reporting one result may take.
const reportTimeout = 15 * time.Second

// Loop runs until its context is done.
type Loop struct {
	// Client is the current client, or nil when the helper is not paired.
	Client func() *protocol.Client
	// State is what to tell the server about this computer right now.
	State   func() protocol.State
	Handler Handler
	Events  Events

	mu      sync.Mutex
	cancel  context.CancelFunc
	nudged  bool
	nudgeCh chan struct{}
}

// New builds a loop.
func New(client func() *protocol.Client, state func() protocol.State, handler Handler, events Events) *Loop {
	return &Loop{Client: client, State: state, Handler: handler, Events: events, nudgeCh: make(chan struct{}, 1)}
}

// Nudge ends the wait that is in flight and starts another at once. It
// is called when anything the server should know changes: a new key, a
// library folder, a different list of slicers.
func (l *Loop) Nudge() {
	l.mu.Lock()
	l.nudged = true
	cancel := l.cancel
	l.mu.Unlock()
	if cancel != nil {
		cancel()
	}
	select {
	case l.nudgeCh <- struct{}{}:
	default:
	}
}

// Run holds one wait open after another. It returns when ctx is done.
func (l *Loop) Run(ctx context.Context) {
	work := make(chan protocol.Request, 16)
	var workers sync.WaitGroup
	workers.Add(1)
	go func() {
		defer workers.Done()
		l.serve(ctx, work)
	}()
	defer func() {
		close(work)
		workers.Wait()
	}()

	attempt := 0
	fastEmpties := 0
	for ctx.Err() == nil {
		client := l.Client()
		if client == nil || !client.HasKey() {
			l.pause(ctx, time.Minute)
			continue
		}
		started := time.Now()
		answer, err := l.waitOnce(ctx, client)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			if l.takeNudge() {
				// The wait was ended on purpose, to send new state.
				attempt = 0
				continue
			}
			var apiErr *protocol.APIError
			if errors.As(err, &apiErr) && apiErr.KeyRejected {
				l.Events.KeyRejected()
				l.pause(ctx, time.Minute)
				continue
			}
			delay := Backoff[min(attempt, len(Backoff)-1)]
			if errors.As(err, &apiErr) && apiErr.RetryAfter > 0 {
				delay = apiErr.RetryAfter
			}
			attempt++
			l.Events.Unreachable(err, delay)
			l.pause(ctx, delay)
			continue
		}
		attempt = 0
		l.takeNudge()
		l.Events.Connected(answer)
		if len(answer.Requests) == 0 {
			// Nothing to do, and it came back at once: hold off before
			// asking again. A wait that was held open properly, or one
			// that brought work, resets the streak.
			if time.Since(started) < FastWait {
				fastEmpties++
				floor := FastFloor
				if fastEmpties >= FastEmptyStreak {
					floor = FastFloorLong
				}
				l.pause(ctx, floor)
			} else {
				fastEmpties = 0
			}
			continue
		}
		fastEmpties = 0
		for _, request := range answer.Requests {
			select {
			case work <- request:
			case <-ctx.Done():
				return
			}
		}
	}
}

// waitOnce holds one wait, in a context Nudge can cancel.
func (l *Loop) waitOnce(ctx context.Context, client *protocol.Client) (protocol.WaitAnswer, error) {
	waitCtx, cancel := context.WithCancel(ctx)
	l.mu.Lock()
	l.cancel = cancel
	l.mu.Unlock()
	defer func() {
		l.mu.Lock()
		l.cancel = nil
		l.mu.Unlock()
		cancel()
	}()
	return client.Wait(waitCtx, l.State())
}

// serve handles requests one at a time, off the loop, so the next wait
// starts while a slicer is still opening.
func (l *Loop) serve(ctx context.Context, work <-chan protocol.Request) {
	for request := range work {
		result := l.Handler.Handle(request)
		client := l.Client()
		if client == nil {
			continue
		}
		reportCtx, cancel := context.WithTimeout(ctx, reportTimeout)
		_ = client.Report(reportCtx, request.ID, result)
		cancel()
	}
}

// pause waits for the delay, for a nudge, or for the end.
func (l *Loop) pause(ctx context.Context, d time.Duration) {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
	case <-timer.C:
	case <-l.nudgeCh:
		l.takeNudge()
	}
}

func (l *Loop) takeNudge() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	was := l.nudged
	l.nudged = false
	return was
}

func min(a, b int) int {
	if a < b {
		return a
	}
	return b
}
