//go:build linux

package linuxdesk

import (
	"errors"
	"log/slog"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"
)

// The session bus, on a connection of the helper's own: the tray library
// keeps the shared one and closes it when the tray ends, and the name
// that keeps one copy running must outlive nothing but this process.

const (
	// busName is the name only one helper may own on the session bus; owning
	// it is being the running helper.
	busName = "org.omnichest3d.Helper"
	busPath = dbus.ObjectPath("/org/omnichest3d/Helper")
	// watcherName is what shows StatusNotifierItems: GNOME's AppIndicator
	// extension, which Ubuntu turns on, and Plasma's tray.
	watcherName = "org.kde.StatusNotifierWatcher"
)

var (
	busOnce sync.Once
	busConn *dbus.Conn
	busErr  error
)

// bus is the helper's own connection to the session bus.
func bus() (*dbus.Conn, error) {
	busOnce.Do(func() {
		busConn, busErr = dbus.ConnectSessionBus()
	})
	return busConn, busErr
}

func hasOwner(conn *dbus.Conn, name string) bool {
	var has bool
	if err := conn.BusObject().Call("org.freedesktop.DBus.NameHasOwner", 0, name).Store(&has); err != nil {
		return false
	}
	return has
}

// Single is the claim that this is the one running helper.
type Single struct{ conn *dbus.Conn }

// ClaimSingleInstance takes the name only one helper may own. `taken` is
// true when another copy owns it already.
func ClaimSingleInstance() (*Single, bool, error) {
	conn, err := bus()
	if err != nil {
		return nil, false, err
	}
	reply, err := conn.RequestName(busName, dbus.NameFlagDoNotQueue)
	if err != nil {
		return nil, false, err
	}
	if reply != dbus.RequestNameReplyPrimaryOwner {
		return nil, true, nil
	}
	return &Single{conn: conn}, false, nil
}

// Release gives the name back, so an installed copy started next can
// take it.
func (s *Single) Release() {
	if s != nil && s.conn != nil {
		_, _ = s.conn.ReleaseName(busName)
		s.conn = nil
	}
}

// quitter is the method a newer copy calls.
type quitter struct{ quit func() }

// Quit is org.omnichest3d.Helper.Quit.
func (q quitter) Quit() *dbus.Error {
	go q.quit()
	return nil
}

// ListenForQuit answers a newer copy's request to stop, which is how an
// update or a removal replaces the running helper; and stops the helper
// when the session bus goes, which is the desktop session ending. On the
// test desktop a logout restarted the user's bus while the user's
// processes lived on, and a helper left without it went on running with
// no tray, no claim to be the one copy and no desktop - still waiting on
// the server as this computer, beside the copy the next login started.
func ListenForQuit(quit func()) (func(), error) {
	conn, err := bus()
	if err != nil {
		return func() {}, err
	}
	if err := conn.Export(quitter{quit}, busPath, busName); err != nil {
		return func() {}, err
	}
	stopped := make(chan struct{})
	go func() {
		select {
		case <-conn.Context().Done():
			slog.Info("the desktop's session bus went away; the helper stops with its session")
			quit()
		case <-stopped:
		}
	}()
	var once sync.Once
	return func() {
		once.Do(func() { close(stopped) })
		_ = conn.Export(nil, busPath, busName)
	}, nil
}

// AskRunningToQuit asks whatever copy owns the name to stop, and reports
// whether one was there to ask.
func AskRunningToQuit() bool {
	conn, err := bus()
	if err != nil || !hasOwner(conn, busName) {
		return false
	}
	return conn.Object(busName, busPath).Call(busName+".Quit", 0).Err == nil
}

// WaitForExit waits until no copy owns the name, at most `timeout`, and
// says whether none does.
func WaitForExit(timeout time.Duration) bool {
	conn, err := bus()
	if err != nil {
		return true
	}
	deadline := time.Now().Add(timeout)
	for hasOwner(conn, busName) {
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(200 * time.Millisecond)
	}
	return true
}

// WaitForTray waits, at most `timeout`, for something on the bus that
// shows tray icons, and says whether there is one. At login the helper
// can start before the shell's tray does, so a moment's absence is not
// "no tray".
func WaitForTray(timeout time.Duration) bool {
	conn, err := bus()
	if err != nil {
		return false
	}
	deadline := time.Now().Add(timeout)
	for !hasOwner(conn, watcherName) {
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(500 * time.Millisecond)
	}
	return true
}

// errNoBus is what a call that needs the session bus says without one.
var errNoBus = errors.New("the desktop's session bus could not be reached")
