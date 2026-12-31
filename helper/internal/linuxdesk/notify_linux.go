//go:build linux

package linuxdesk

import (
	"log/slog"
	"slices"
	"strings"
	"sync"

	"github.com/godbus/dbus/v5"
)

// Notifications go to org.freedesktop.Notifications, which GNOME and
// Plasma both answer. One with a click carries the "default" action -
// clicking the notification itself - and the click runs when the server
// says it was invoked.

const (
	notifyName  = "org.freedesktop.Notifications"
	notifyPath  = dbus.ObjectPath("/org/freedesktop/Notifications")
	notifyIface = "org.freedesktop.Notifications"
)

type notifier struct {
	appName string
	icon    string

	once   sync.Once
	markup bool

	mu      sync.Mutex
	clicks  map[uint32]func()
	clicked func()
}

// start asks once whether the server reads markup in a body, and listens
// for clicks.
func (n *notifier) start(conn *dbus.Conn) {
	n.once.Do(func() {
		var capabilities []string
		if err := conn.Object(notifyName, notifyPath).Call(notifyIface+".GetCapabilities", 0).Store(&capabilities); err == nil {
			n.markup = slices.Contains(capabilities, "body-markup")
		}
		for _, member := range []string{"ActionInvoked", "NotificationClosed"} {
			_ = conn.AddMatchSignal(dbus.WithMatchInterface(notifyIface), dbus.WithMatchMember(member))
		}
		signals := make(chan *dbus.Signal, 16)
		conn.Signal(signals)
		go n.listen(signals)
	})
}

func (n *notifier) listen(signals <-chan *dbus.Signal) {
	for signal := range signals {
		if signal == nil || len(signal.Body) == 0 {
			continue
		}
		id, ok := signal.Body[0].(uint32)
		if !ok {
			continue
		}
		n.mu.Lock()
		click := n.clicks[id]
		switch signal.Name {
		case notifyIface + ".ActionInvoked":
			delete(n.clicks, id)
		case notifyIface + ".NotificationClosed":
			delete(n.clicks, id)
			click = nil
		default:
			click = nil
		}
		n.mu.Unlock()
		if click != nil {
			go click()
		}
	}
}

// escapeMarkup is a body as a server that reads markup shows it as text:
// a file called "Tools & Toys" or "<v2>" would otherwise be taken for a
// tag, or make the server drop the body.
func escapeMarkup(s string) string {
	return strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;").Replace(s)
}

// show sends one notification; `click`, or the Run's click when it is nil,
// runs when it is clicked. The Run's click opens the Computers page, which is
// where a plain notification leads: a library added, and an update to the
// helper.
func (n *notifier) show(title, text string, click func()) {
	conn, err := bus()
	if err != nil {
		slog.Warn("a notification could not be shown", "error", err, "text", text)
		return
	}
	n.start(conn)
	if n.markup {
		text = escapeMarkup(text)
	}
	n.mu.Lock()
	if click == nil {
		click = n.clicked
	}
	n.mu.Unlock()
	var actions []string
	if click != nil {
		actions = []string{"default", "Open"}
	}
	hints := map[string]dbus.Variant{"desktop-entry": dbus.MakeVariant(strings.TrimSuffix(entryName, ".desktop"))}
	var id uint32
	call := conn.Object(notifyName, notifyPath).Call(notifyIface+".Notify", 0,
		n.appName, uint32(0), n.icon, title, text, actions, hints, int32(-1))
	if err := call.Store(&id); err != nil {
		slog.Warn("a notification could not be shown", "error", err, "text", text)
		return
	}
	if click != nil {
		n.mu.Lock()
		n.clicks[id] = click
		n.mu.Unlock()
	}
}

func (n *notifier) setClicked(click func()) {
	n.mu.Lock()
	defer n.mu.Unlock()
	n.clicked = click
}
