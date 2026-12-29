// Package printers keeps the tray menu's printer lines current
// (architecture.md, "The helper"): it asks the server what each
// monitored printer is doing, as often as the server says to, and holds
// the last answer for the next time the menu is opened.
//
// It never talks to a printer. The server does, through a read-only
// allow-list that exists because a plain GET once stopped one, and a
// helper on every desktop asking the printers again would put that
// allow-list in two places ("The decisions so far", 14). The one thing
// it may open is a printer's front page, in the browser, when its line
// is clicked - see WebPage.
package printers

import (
	"context"
	"errors"
	"log/slog"
	"net/url"
	"strings"
	"sync"
	"time"

	"omnichest3d/helper/internal/plaintext"
	"omnichest3d/helper/internal/protocol"
)

const (
	// DefaultPoll is used when the server names no interval.
	DefaultPoll = 10 * time.Second
	// MinPoll and MaxPoll bound what the server may ask for, so a bad
	// answer can neither hammer it nor silence the menu for good.
	MinPoll = 5 * time.Second
	MaxPoll = 10 * time.Minute
	// AfterFailure is the wait after an ask that got no answer. The relay
	// already reports the server as unreachable; this only has to notice
	// when it is back.
	AfterFailure = 30 * time.Second
	// NotOffered is the wait when the server is older than this call. It
	// still asks now and then, so updating the server is enough.
	NotOffered = 10 * time.Minute
	// Unpaired is the wait with no key, cut short by Nudge once there is
	// one.
	Unpaired = time.Minute
)

// Watch asks the server about its printers until its context is done.
type Watch struct {
	// Client is the current client, or nil when the helper has no server.
	Client func() *protocol.Client
	// Log may be nil.
	Log *slog.Logger
	// OnAnswer, when set, runs after every ask, on the watch's own
	// goroutine: the tray redraws its icon and tooltip, which name the
	// prints under way.
	OnAnswer func()

	mu      sync.Mutex
	current protocol.Printers
	failing bool
	nudgeCh chan struct{}
}

// New builds a watch.
func New(client func() *protocol.Client, log *slog.Logger) *Watch {
	return &Watch{Client: client, Log: log, nudgeCh: make(chan struct{}, 1)}
}

// Current is each printer as the server last described it. It is empty
// whenever the last ask failed: a line that might be minutes old would
// say "Printing" about a print that has finished.
func (w *Watch) Current() []protocol.Printer {
	return w.Answer().Printers
}

// Answer is the same with the states the printers are in, for the menu.
func (w *Watch) Answer() protocol.Printers {
	w.mu.Lock()
	defer w.mu.Unlock()
	return protocol.Printers{
		Printers: append([]protocol.Printer{}, w.current.Printers...),
		States:   append([]protocol.PrinterState{}, w.current.States...),
	}
}

// Nudge ends the wait before the next ask. It is called when the server
// or the key changes, so a new pairing shows its printers at once.
func (w *Watch) Nudge() {
	select {
	case w.nudgeCh <- struct{}{}:
	default:
	}
}

// Run asks, waits as long as the answer says, and asks again.
func (w *Watch) Run(ctx context.Context) {
	for ctx.Err() == nil {
		next := w.Once(ctx)
		timer := time.NewTimer(next)
		select {
		case <-ctx.Done():
		case <-timer.C:
		case <-w.nudgeCh:
		}
		timer.Stop()
	}
}

// Once asks the server one time, keeps what it said, and returns how long
// to wait before asking again.
func (w *Watch) Once(ctx context.Context) time.Duration {
	client := w.Client()
	if client == nil || !client.HasKey() {
		w.keep(protocol.Printers{})
		return Unpaired
	}
	answer, err := client.Printers(ctx)
	if errors.Is(err, protocol.ErrNotOffered) {
		w.keep(protocol.Printers{})
		w.report(nil)
		return NotOffered
	}
	if err != nil {
		w.keep(protocol.Printers{})
		w.report(err)
		return AfterFailure
	}
	w.keep(answer)
	w.report(nil)
	return Interval(answer.Poll)
}

// Interval is the server's poll, in seconds, kept within bounds.
func Interval(seconds int) time.Duration {
	if seconds <= 0 {
		return DefaultPoll
	}
	d := time.Duration(seconds) * time.Second
	if d < MinPoll {
		return MinPoll
	}
	if d > MaxPoll {
		return MaxPoll
	}
	return d
}

func (w *Watch) keep(answer protocol.Printers) {
	w.mu.Lock()
	w.current = answer
	w.mu.Unlock()
	if w.OnAnswer != nil {
		w.OnAnswer()
	}
}

// report logs the change between answering and not, not every failure:
// ten seconds apart, a server that is down would fill the log.
func (w *Watch) report(err error) {
	w.mu.Lock()
	was := w.failing
	w.failing = err != nil
	w.mu.Unlock()
	if w.Log == nil {
		return
	}
	if err != nil && !was {
		w.Log.Warn("could not ask the server about the printers", "error", err)
	} else if err == nil && was {
		w.Log.Info("the server answers about the printers again")
	}
}

// Line is a printer as its menu line: "VCore 3 500: Printing 83% · …", or
// its name alone when the server has nothing to say of it: a printer with
// no live status.
// Both halves come from the server, so anything that would act on a
// menu rather than print in it - a tab starts a column, a line break
// another line - becomes a space.
func Line(p protocol.Printer) string {
	if p.Summary == "" {
		return plaintext.Line(p.Name)
	}
	return plaintext.Line(p.Name) + ": " + plaintext.Line(p.Summary)
}

// WebPage is the printer's front page, where Mainsail or Fluidd lives, or
// "" when the server sent nothing that is safe to open.
//
// Safe means the root and nothing else: http or https, a host, no user
// name, no path beyond "/", no query and no fragment. A plain GET to
// /printer/emergency_stop stops the printer, so a path is refused here
// even though the server already strips it - a click must never be able
// to become that request.
func WebPage(p protocol.Printer) string {
	u, err := url.Parse(p.WebURL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Opaque != "" ||
		u.Hostname() == "" || u.User != nil || (u.Path != "" && u.Path != "/") ||
		u.RawQuery != "" || u.ForceQuery || u.Fragment != "" {
		return ""
	}
	return u.Scheme + "://" + u.Host + "/"
}

// Printing is whether any printer has a print under way, printing or
// paused: the icon's blue dot.
func Printing(printers []protocol.Printer) bool {
	for _, p := range printers {
		if p.Printing {
			return true
		}
	}
	return false
}

// Glances are the tooltip's line for each print under way, in the
// server's order: "V-Core 3 500 · 43% · ETA 21:30".
func Glances(printers []protocol.Printer, now time.Time) []string {
	var lines []string
	for _, p := range printers {
		if !p.Printing {
			continue
		}
		if line := Glance(p, now); line != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

// Glance is a print's tooltip line: the server's words, with the finish
// put where it says "{eta}" in this computer's own clock (ETAWords). The
// server keeps UTC; the person reading the tooltip may not.
func Glance(p protocol.Printer, now time.Time) string {
	return plaintext.Line(strings.ReplaceAll(p.Glance, "{eta}", ETAWords(p.ETA, now)))
}

// ETAWords is a finish as a reader wants it: "21:30" on the day,
// "19-Nov, 02:15" after it, in this computer's time zone. "?" for one
// that cannot be read; the server sends "{eta}" only with a time.
func ETAWords(eta string, now time.Time) string {
	at, err := time.Parse(time.RFC3339, eta)
	if err != nil {
		return "?"
	}
	at = at.In(now.Location())
	if y, m, d := at.Date(); y == now.Year() && m == now.Month() && d == now.Day() {
		return at.Format("15:04")
	}
	return at.Format("02-Jan, 15:04")
}
