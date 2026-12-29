package macdesk

import (
	"strconv"
	"sync"
)

// Notifications on a Mac: macOS's own notification service, as
// measured on a Mac, shows them for an app signed the basic way, as the
// helper is, once the person has allowed it. macOS says which notification
// was clicked by the identifier it was shown with, and keeps it in
// Notification Center after its banner goes, so a click may come long
// after it was shown; noticeBook keeps, for the last noticesKept shown,
// what clicking each does. This half is plain Go, so it is tested on any
// computer; the half that talks to macOS is notify_darwin.go.

// noticesKept is how many notifications shown last a click is kept for:
// more than Notification Center shows of one app at a glance.
const noticesKept = 32

// noticeBook is the click of each notification shown, by its identifier.
// Safe from any goroutine.
type noticeBook struct {
	mu     sync.Mutex
	next   int
	clicks map[string]func()
	order  []string
	// plain runs for a notification shown with no click of its own
	// (Notify): the tray's Run's `clicked`, as on Windows and Linux.
	plain func()
}

// add keeps `click` (nil: plain's) for a notification about to be shown,
// and returns the identifier to show it with. The oldest kept is dropped
// past noticesKept.
func (b *noticeBook) add(click func()) string {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.clicks == nil {
		b.clicks = map[string]func(){}
	}
	b.next++
	id := "omnichest-" + strconv.Itoa(b.next)
	b.clicks[id] = click
	b.order = append(b.order, id)
	if len(b.order) > noticesKept {
		delete(b.clicks, b.order[0])
		b.order = b.order[1:]
	}
	return id
}

// setPlain is what a notification with no click of its own does.
func (b *noticeBook) setPlain(plain func()) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.plain = plain
}

// clicked is what the notification shown as `id` does when clicked, or
// nil: one dropped, or one an earlier run of the helper showed, which
// Notification Center still holds and this run knows nothing of.
func (b *noticeBook) clicked(id string) func() {
	b.mu.Lock()
	defer b.mu.Unlock()
	click, known := b.clicks[id]
	if !known {
		return nil
	}
	if click == nil {
		return b.plain
	}
	return click
}
