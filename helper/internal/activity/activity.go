// Package activity keeps the tray's lines about what the server is doing current
// (architecture.md, "The helper"): it asks the server what is running, as often as the
// server says to, and holds the last answer for the menu, the tooltip and the icon.
//
// The server writes every word: a task's line, its details and its tooltip glance, a
// failed job's line, a warning's line. This package only decides what goes where - so a
// wording change on the server needs no new helper, which another admin could not
// build. It never pauses or stops anything: a line opens the task's page, where the
// buttons are.
package activity

import (
	"context"
	"errors"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"time"

	"omnichest3d/helper/internal/plaintext"
	"omnichest3d/helper/internal/printers"
	"omnichest3d/helper/internal/protocol"
)

const (
	// DefaultPoll is used when the server names no interval.
	DefaultPoll = 30 * time.Second
	// MinPoll and MaxPoll bound what the server may ask for. The server
	// asks every 3 s while something runs, the pace of its own top bar,
	// and an answer is read from memory there, so 3 s is the floor.
	MinPoll = 3 * time.Second
	MaxPoll = 10 * time.Minute
	// AfterFailure is the wait after an ask that got no answer.
	AfterFailure = 30 * time.Second
	// NotOffered is the wait when the server is older than this call.
	NotOffered = 10 * time.Minute
	// Unpaired is the wait with no key, cut short by Nudge once there is
	// one.
	Unpaired = time.Minute
)

// Watch asks the server what it is doing until its context is done.
type Watch struct {
	// Client is the current client, or nil when the helper has no server.
	Client func() *protocol.Client
	// Log may be nil.
	Log *slog.Logger
	// OnAnswer, when set, runs after every ask, on the watch's own
	// goroutine: with the answer and true, or with nothing and false when
	// there was none to read (no key, no server, an older server, a
	// failure). The tray redraws its icon and tooltip there, and a failure
	// is told only on a real answer - a server that did not answer has
	// not said its failures are over.
	OnAnswer func(answer protocol.Activity, ok bool)

	mu      sync.Mutex
	current protocol.Activity
	failing bool
	nudgeCh chan struct{}
}

// New builds a watch.
func New(client func() *protocol.Client, log *slog.Logger) *Watch {
	return &Watch{Client: client, Log: log, nudgeCh: make(chan struct{}, 1)}
}

// Current is the server's last answer. It is empty whenever the last ask
// failed: a line minutes old would say 61% about a task that has
// finished.
func (w *Watch) Current() protocol.Activity {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.current
}

// Nudge ends the wait before the next ask: when the server or the key
// changes.
func (w *Watch) Nudge() {
	if w == nil {
		// A guard: saveConfig once ran before the watches existed, for a key
		// from before key_server was recorded (App.stampKeyServer, which now
		// runs after them).
		return
	}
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
		w.keep(protocol.Activity{}, false)
		return Unpaired
	}
	answer, err := client.Activity(ctx)
	if errors.Is(err, protocol.ErrNotOffered) {
		w.report(nil)
		w.keep(protocol.Activity{}, false)
		return NotOffered
	}
	if err != nil {
		w.report(err)
		w.keep(protocol.Activity{}, false)
		return AfterFailure
	}
	w.report(nil)
	w.keep(answer, true)
	return Interval(answer.Poll)
}

// Changed is what a wait's answer says of what is running: its stamp,
// and whether it differs from `last`, the one the helper last saw - when
// it does, the watch asks at once instead of at its next ask, 30 seconds
// apart while nothing runs. A server from before the stamp says nothing,
// and nothing has changed.
func Changed(last string, answer protocol.WaitAnswer) (string, bool) {
	if answer.Activity == nil {
		return last, false
	}
	return *answer.Activity, *answer.Activity != last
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

func (w *Watch) keep(answer protocol.Activity, ok bool) {
	w.mu.Lock()
	w.current = answer
	w.mu.Unlock()
	if w.OnAnswer != nil {
		w.OnAnswer(answer, ok)
	}
}

// report logs the change between answering and not, not every failure.
func (w *Watch) report(err error) {
	w.mu.Lock()
	was := w.failing
	w.failing = err != nil
	w.mu.Unlock()
	if w.Log == nil {
		return
	}
	if err != nil && !was {
		w.Log.Warn("could not ask the server what it is doing", "error", err)
	} else if err == nil && was {
		w.Log.Info("the server answers what it is doing again")
	}
}

// --- what the tray makes of an answer -------------------------------------
//
// Every string from the server passes through plaintext.Line before it is
// shown: a tab or a line break would act on a menu instead of printing in
// it, and a NUL crashes Windows' own string routines.

// Line is a task's menu line: "Drawing thumbnails in Models: 61%". A
// server from before the tray's words sent its words alone.
func Line(t protocol.Task) string {
	return plaintext.Line(first(t.Line, t.Words))
}

// Glance is a task's line in the tooltip: "Thumbnails · Models 61%".
func Glance(t protocol.Task) string {
	return plaintext.Line(first(t.Glance, t.Line, t.Words))
}

// Details are what a task's submenu says, a line each: its numbers, its
// time left, that it is stopping. None on a viewer's key.
func Details(t protocol.Task) []string {
	var details []string
	for _, line := range t.Details {
		if line = plaintext.Line(line); line != "" {
			details = append(details, line)
		}
	}
	return details
}

// Busy is whether a task is running: the icon's mark.
func Busy(a protocol.Activity) bool {
	return len(a.Tasks) > 0
}

// Failed are the job slots whose last job failed, as the server lists
// them: for as long as its top bar's dot is red, until that slot runs
// again. A viewer's key lists none.
func Failed(a protocol.Activity) []protocol.FinishedTask {
	var failed []protocol.FinishedTask
	for _, f := range a.Finished {
		if f.Outcome == "failed" {
			failed = append(failed, f)
		}
	}
	return failed
}

// FailedLine is a failed job's menu line: "Drawing thumbnails in Models
// failed".
func FailedLine(f protocol.FinishedTask) string {
	if f.Line != "" {
		return plaintext.Line(f.Line)
	}
	return plaintext.Line(f.Words + " failed")
}

// Lines are a failed job's result, a line each, for its submenu.
func Lines(f protocol.FinishedTask) []string {
	var lines []string
	for _, line := range f.Lines {
		if line = plaintext.Line(line); line != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

// Notice is what the notification for a failure says: its line, and the
// first line of what went wrong.
func Notice(f protocol.FinishedTask) string {
	text := FailedLine(f)
	if lines := Lines(f); len(lines) > 0 {
		text += ": " + lines[0]
	}
	return text
}

// failureKey tells one failure from another: its job, when it ended and
// its line. The same failure listed again keeps its key; the slot's next
// job, failing too, has another.
func failureKey(f protocol.FinishedTask) string {
	return f.Kind + "|" + f.At + "|" + f.Line
}

// News are the failures in `a` this computer has not been told about,
// and `keep` the keys to remember from now on: those still listed. A
// failure the server no longer lists - its slot ran again, the server
// restarted - is forgotten, so the list never grows. Asked only of a
// real answer: an empty answer from a server that did not answer would
// forget them all, and tell them all again when it came back.
func News(seen []string, a protocol.Activity) (news []protocol.FinishedTask, keep []string) {
	told := make(map[string]bool, len(seen))
	for _, key := range seen {
		told[key] = true
	}
	for _, f := range Failed(a) {
		key := failureKey(f)
		if !told[key] {
			news = append(news, f)
		}
		keep = append(keep, key)
	}
	return news, keep
}

// Warned is whether the tool has a warning: the icon's yellow mark.
func Warned(a protocol.Activity) bool {
	return len(a.Warnings) > 0
}

// WarningLine is a warning's line, with the moment it began written in
// this computer's clock, as a print's finish is (printers.ETAWords):
// "Spoolman has not answered since 14:02." The server keeps UTC; the
// person reading the tray may not.
func WarningLine(w protocol.Warning, now time.Time) string {
	line := w.Line
	if strings.Contains(line, "{since}") {
		line = strings.ReplaceAll(line, "{since}", printers.ETAWords(w.Since, now))
	}
	return plaintext.Line(line)
}

// WarningLines are the tooltip's line for each warning, in the server's
// order.
func WarningLines(a protocol.Activity, now time.Time) []string {
	var lines []string
	for _, w := range a.Warnings {
		if line := WarningLine(w, now); line != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

// warningKey tells one warning from another: what put it there and when
// it began. The same warning listed again keeps its key; one that went
// and came back has another moment, so it is told again.
func warningKey(w protocol.Warning) string {
	return w.Key + "|" + w.Since
}

// WarningNews are the warnings in `a` marked to be told that this
// computer has not been told about, and `keep` the keys to remember from
// now on: those still listed, as News keeps the failures'. Asked only of
// a real answer, for the reason News is.
func WarningNews(seen []string, a protocol.Activity) (news []protocol.Warning, keep []string) {
	told := make(map[string]bool, len(seen))
	for _, key := range seen {
		told[key] = true
	}
	for _, w := range a.Warnings {
		if !w.Notify {
			continue
		}
		key := warningKey(w)
		if !told[key] {
			news = append(news, w)
		}
		keep = append(keep, key)
	}
	return news, keep
}

// NoticeNews are the notices in `a` this computer has not been told, and
// `keep` the keys to remember from now on: those still listed, as News
// keeps the failures'. Asked only of a real answer, for the reason News
// is. A notice with no words is never told.
func NoticeNews(seen []string, a protocol.Activity) (news []protocol.Notice, keep []string) {
	told := make(map[string]bool, len(seen))
	for _, key := range seen {
		told[key] = true
	}
	for _, n := range a.Notices {
		if n.Line = plaintext.Line(n.Line); n.Line == "" {
			continue
		}
		if !told[n.Key] {
			news = append(news, n)
		}
		keep = append(keep, n.Key)
	}
	return news, keep
}

// TooltipLimit is how much of a tooltip Windows shows: NOTIFYICONDATA's
// szTip holds 128 UTF-16 units, the last of them the terminating NUL.
const TooltipLimit = 127

// Tooltip is the icon's tooltip: the helper's own line, then the lines
// in `first` - a line a warning, then a line a print under way - then a
// line a running task, as many as fit, and "+N more" for the rest. The
// warnings come first because they ask for something to be put right;
// the prints next, as each has a time it ends at; the tasks are in the
// menu.
func Tooltip(head string, first []string, a protocol.Activity) string {
	glances := append([]string{}, first...)
	for _, t := range a.Tasks {
		if g := Glance(t); g != "" {
			glances = append(glances, g)
		}
	}
	for shown := len(glances); shown >= 0; shown-- {
		text := head
		for _, g := range glances[:shown] {
			text += "\n" + g
		}
		if rest := len(glances) - shown; rest > 0 {
			text += "\n+" + strconv.Itoa(rest) + " more"
		}
		if units(text) <= TooltipLimit {
			return text
		}
	}
	// The helper's own line alone is too long; Windows cuts it.
	return head
}

// units is the length of s in UTF-16 units, what Windows counts.
func units(s string) int {
	n := 0
	for _, r := range s {
		if r >= 0x10000 {
			n += 2
		} else {
			n++
		}
	}
	return n
}

func first(values ...string) string {
	for _, v := range values {
		if v != "" {
			return v
		}
	}
	return ""
}
