package app

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/relay"
)

func discardLog() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

// The helper fetching its own update: on a desktop that installs it, the
// menu's line asks, fetches the build with the key, holds it to the size and
// SHA-256 the server offered, and hands it to the desktop; anything else
// leaves this copy running as it is. Elsewhere the line opens the Computers page,
// as before.

const fetchedVersion = "0.1.4+fetched"

// shipZip has the server offer `offered` and send `sent` for it.
func (s *fakeServer) shipZip(offered, sent []byte) {
	sum := sha256.Sum256(offered)
	s.mu.Lock()
	defer s.mu.Unlock()
	s.shipped = &protocol.Shipped{
		Version: fetchedVersion, BuiltAt: "2026-11-29T20:00:00Z",
		Size: int64(len(offered)), SHA256: hex.EncodeToString(sum[:]),
	}
	s.download = sent
}

func (s *fakeServer) fetchList() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.fetches)
}

// updatingHelper is a paired helper on a desktop that fetches its own
// update, the server offering `offered` and sending `sent`, its menu
// showing the line.
func updatingHelper(t *testing.T, offered, sent []byte, yes ...bool) (*fakeServer, *fakeDesktop, string) {
	t.Helper()
	server := newFakeServer(t)
	server.shipZip(offered, sent)
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	desk.updatesItself = true
	desk.ask.questions = yes
	start(t, store, desk)
	eventually(t, "the menu's line", func() bool {
		for _, item := range desk.tray.items() {
			if item.Label == "Update available ("+fetchedVersion+")" {
				return true
			}
		}
		return false
	})
	return server, desk, store.Dir()
}

// downloadsLeft are the fetched files still in the settings folder.
func downloadsLeft(t *testing.T, dir string) []string {
	t.Helper()
	left, err := filepath.Glob(filepath.Join(dir, "update-*"))
	if err != nil {
		t.Fatal(err)
	}
	return left
}

func TestAnUpdateFromTheMenuIsFetchedCheckedAndStarted(t *testing.T) {
	zip := []byte("PK\x03\x04 the new helper's app")
	server, desk, dir := updatingHelper(t, zip, zip, true)

	desk.tray.item(t, "Update available").Do()
	eventually(t, "the update started", func() bool { started, _ := desk.started(); return len(started) == 1 })

	started, paths := desk.started()
	if !bytes.Equal(started[0], zip) {
		t.Errorf("started %q, not the helper offered", started[0])
	}
	if filepath.Dir(paths[0]) != dir {
		t.Errorf("fetched into %s, not the settings folder %s", paths[0], dir)
	}
	if !desk.ask.wasAsked("question: Update the OmniChest 3D helper to " + fetchedVersion + "?") {
		t.Errorf("not asked first: %v", desk.ask.askedList())
	}
	if fetches := server.fetchList(); len(fetches) != 1 || !strings.HasPrefix(fetches[0], "OmniChest3D-Helper/") {
		t.Errorf("fetched %v", fetches)
	}
	// No browser: the Computers page is never opened for it.
	if _, urls, _, _ := desk.recorded(); slices.Contains(urls, server.URL+"/computers") {
		t.Errorf("opened %v", urls)
	}
	eventually(t, "the fetched file removed", func() bool { return len(downloadsLeft(t, dir)) == 0 })
	if desk.ask.count("error") != 0 {
		t.Errorf("an error was shown: %v", desk.ask.askedList())
	}
}

// A Mac shows the notification now, and clicking it does what the
// menu's line does there, asking first; it never sends the person to My
// computers, whose download would bring macOS's six steps back.
func TestOnADesktopThatUpdatesItselfTheNotificationInstallsIt(t *testing.T) {
	zip := []byte("PK\x03\x04 the new helper's app")
	server, desk, _ := updatingHelper(t, zip, zip, true)
	notice := "An update to the helper is available (" + fetchedVersion + "). Click here to install it."
	eventually(t, "the notification", func() bool { return desk.tray.noted(notice) })
	if desk.tray.noted("the Computers page") {
		t.Errorf("said %v", desk.tray.noteList())
	}

	desk.tray.clickNote(t, "Click here to install it.")
	eventually(t, "the update started", func() bool { started, _ := desk.started(); return len(started) == 1 })
	if !desk.ask.wasAsked("question: Update the OmniChest 3D helper to " + fetchedVersion + "?") {
		t.Errorf("not asked first: %v", desk.ask.askedList())
	}
	if _, urls, _, _ := desk.recorded(); slices.Contains(urls, server.URL+"/computers") {
		t.Errorf("opened %v", urls)
	}
}

// Elsewhere it still sends the user to Computers.
func TestElsewhereTheNotificationOpensMyComputers(t *testing.T) {
	zip := []byte("PK\x03\x04 the new helper's app")
	server := newFakeServer(t)
	server.shipZip(zip, zip)
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	start(t, store, desk)
	notice := "An update to the helper is available (" + fetchedVersion + "). Click here to get it from the Computers page."
	eventually(t, "the notification", func() bool { return desk.tray.noted(notice) })
	desk.tray.clickNote(t, "Click here to get it")
	eventually(t, "the Computers page", func() bool {
		_, urls, _, _ := desk.recorded()
		return slices.Contains(urls, server.URL+"/computers")
	})
	if len(server.fetchList()) != 0 || desk.ask.count("question") != 0 {
		t.Errorf("fetched %v, asked %v", server.fetchList(), desk.ask.askedList())
	}
}

func TestAFetchedUpdateThatIsNotTheOneOfferedIsNeverStarted(t *testing.T) {
	offered := []byte("PK\x03\x04 the new helper's app")
	for name, c := range map[string]struct {
		sent []byte
		why  string
	}{
		"another build": {[]byte("PK\x03\x04 the new helper's apq"), "its SHA-256 is not the one the server stated"},
		"cut short":     {offered[:10], fmt.Sprintf("it is 10 bytes, where the server stated %d", len(offered))},
		"longer":        {append(append([]byte{}, offered...), 'x'), fmt.Sprintf("it is larger than the %d bytes the server stated", len(offered))},
	} {
		sent, why := c.sent, c.why
		t.Run(name, func(t *testing.T) {
			server, desk, dir := updatingHelper(t, offered, sent, true)
			desk.tray.item(t, "Update available").Do()
			eventually(t, "the refusal", func() bool { return desk.ask.count("error") == 1 })
			if !desk.ask.wasAsked("error: The update was not installed: " + why +
				", so it is not the helper the server offers.\n\nThis helper goes on as it is.") {
				t.Errorf("said %v", desk.ask.askedList())
			}
			if started, _ := desk.started(); len(started) != 0 {
				t.Error("a download that is not the one offered was started")
			}
			if left := downloadsLeft(t, dir); len(left) != 0 {
				t.Errorf("left %v", left)
			}
			if len(server.fetchList()) != 1 {
				t.Errorf("fetched %d times", len(server.fetchList()))
			}
			// Still running, still offering it.
			if desk.tray.item(t, "Update available").Label != "Update available ("+fetchedVersion+")" {
				t.Error("the menu no longer offers the update")
			}
		})
	}
}

func TestAnUpdateNotWantedIsNotFetched(t *testing.T) {
	zip := []byte("PK\x03\x04 the new helper's app")
	server, desk, _ := updatingHelper(t, zip, zip, false)
	desk.tray.item(t, "Update available").Do()
	eventually(t, "the question", func() bool { return desk.ask.count("question") == 1 })
	seen := server.waits()
	eventually(t, "a wait after it", func() bool { return server.waits() > seen })
	if len(server.fetchList()) != 0 {
		t.Error("fetched an update the person said no to")
	}
	if started, _ := desk.started(); len(started) != 0 {
		t.Error("started one")
	}
}

func TestAnUpdateTheDesktopCannotStartLeavesThisCopy(t *testing.T) {
	zip := []byte("PK\x03\x04 the new helper's app")
	server := newFakeServer(t)
	server.shipZip(zip, zip)
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	desk.updatesItself = true
	desk.ask.questions = []bool{true}
	desk.startUpdate = func(string) error { return errors.New("the update holds no OmniChest 3D Helper program") }
	start(t, store, desk)
	eventually(t, "the menu's line", func() bool {
		return slices.ContainsFunc(desk.tray.items(), func(item desktop.MenuItem) bool {
			return strings.HasPrefix(item.Label, "Update available")
		})
	})
	desk.tray.item(t, "Update available").Do()
	eventually(t, "the error", func() bool { return desk.ask.count("error") == 1 })
	if !desk.ask.wasAsked("could not be started:\n\nthe update holds no OmniChest 3D Helper program") {
		t.Errorf("said %v", desk.ask.askedList())
	}
	eventually(t, "the fetched file removed", func() bool { return len(downloadsLeft(t, store.Dir())) == 0 })
}

// An old server says no size or hash: the update is on the Computers page, as
// everywhere else, and nothing is fetched.
func TestAnUpdateWithNothingToCheckItByOpensMyComputers(t *testing.T) {
	server := newFakeServer(t)
	server.ship(fetchedVersion, "2026-11-29T20:00:00Z")
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	desk.updatesItself = true
	start(t, store, desk)
	eventually(t, "the menu's line", func() bool {
		return slices.ContainsFunc(desk.tray.items(), func(item desktop.MenuItem) bool {
			return strings.HasPrefix(item.Label, "Update available")
		})
	})
	desk.tray.item(t, "Update available").Do()
	eventually(t, "the Computers page", func() bool {
		_, urls, _, _ := desk.recorded()
		return slices.Contains(urls, server.URL+"/computers")
	})
	if desk.ask.count("question") != 0 || len(server.fetchList()) != 0 {
		t.Errorf("asked %v, fetched %v", desk.ask.askedList(), server.fetchList())
	}
}

// Windows and Linux: the line opens Computers.
func TestElsewhereTheUpdateIsOnMyComputers(t *testing.T) {
	zip := []byte("PK\x03\x04 the new helper's app")
	server := newFakeServer(t)
	server.shipZip(zip, zip)
	store := pairedStore(t, server.URL)
	desk := newFakeDesktop()
	start(t, store, desk)
	eventually(t, "the menu's line", func() bool {
		return slices.ContainsFunc(desk.tray.items(), func(item desktop.MenuItem) bool {
			return strings.HasPrefix(item.Label, "Update available")
		})
	})
	desk.tray.item(t, "Update available").Do()
	eventually(t, "the Computers page", func() bool {
		_, urls, _, _ := desk.recorded()
		return slices.Contains(urls, server.URL+"/computers")
	})
	if len(server.fetchList()) != 0 {
		t.Error("fetched on a desktop that does not install its own update")
	}
}

// A Mac refuses every connection until its local network question is
// answered, and the helper says so where the server could not be reached.
func TestAServerNotReachedSaysWhatTheDesktopMayBeWaitingFor(t *testing.T) {
	for _, words := range []string{"", "If macOS asked, press Allow."} {
		desk := newFakeDesktop()
		desk.cannotReach = words
		desk.ask.entries = []string{"127.0.0.1:1"}
		a := &App{store: openStore(t), log: discardLog(), desk: desk, ask: desk.ask, platform: desk.Platform()}
		if a.askServer() {
			t.Fatal("an address nothing answers at was saved")
		}
		asked := desk.ask.askedList()
		warning := ""
		for _, line := range asked {
			if strings.HasPrefix(line, "warning: That server could not be reached:") {
				warning = line
			}
		}
		if warning == "" || strings.HasSuffix(warning, "\n\n"+words) != (words != "") ||
			(words == "" && strings.Contains(warning, "Allow")) {
			t.Errorf("%q: %v", words, asked)
		}
	}
}

// macOS can go on refusing a helper it has allowed, and nothing on its
// screen says so. The helper does, once the tries are at their slowest: in
// the menu and the tooltip while it lasts, and in one notification until
// the server has answered again. Never for a server that is off or refuses,
// nor on a desktop that keeps no such switch.
func TestAComputerThatRefusesTheHelperTheNetworkIsNamed(t *testing.T) {
	const line, notice = "Turn the switch off and on", "The switch is in Settings."
	noRoute := &url.Error{Op: "Post", URL: "http://tower:9791", Err: &net.OpError{Op: "dial", Err: os.NewSyscallError("connect", syscall.EHOSTUNREACH)}}
	off := &url.Error{Op: "Post", URL: "http://tower:9791", Err: context.DeadlineExceeded}
	refused := &url.Error{Op: "Post", URL: "http://tower:9791", Err: os.NewSyscallError("connect", syscall.ECONNREFUSED)}
	slowest := relay.Backoff[len(relay.Backoff)-1]

	for _, words := range []desktop.Refusal{{Line: line, Notice: notice}, {}} {
		desk := newFakeDesktop()
		desk.refused = words
		a := &App{store: openStore(t), log: discardLog(), desk: desk, ask: desk.ask, tray: desk.tray, platform: desk.Platform()}
		a.cfg = config.Config{Server: "http://tower:9791"}
		const waiting = "Can't reach http://tower:9791, trying again"
		shown := func(what string, want string, notices int) {
			t.Helper()
			if words.Line == "" {
				want, notices = waiting, 0
			}
			if got := a.trayState().line; got != want {
				t.Errorf("%s: the line is %q, not %q", what, got, want)
			}
			count := 0
			desk.tray.mu.Lock()
			defer desk.tray.mu.Unlock()
			for _, text := range desk.tray.notes {
				if text == notice {
					count++
				}
			}
			if count != notices {
				t.Errorf("%s: %d notifications, not %d", what, count, notices)
			}
		}

		a.Unreachable(noRoute, time.Second)
		shown("a first failure", waiting, 0)
		a.Unreachable(off, slowest)
		shown("a server switched off", waiting, 0)
		a.Unreachable(refused, slowest)
		shown("a server that refuses", waiting, 0)
		a.Unreachable(noRoute, slowest)
		a.Unreachable(noRoute, slowest)
		shown("refused here", line, 1)
		a.Connected(protocol.WaitAnswer{})
		a.Unreachable(noRoute, time.Second)
		shown("after an answer", waiting, 1)
		a.Unreachable(noRoute, slowest)
		shown("refused again", line, 2)
	}
}

// A Quit during the download cuts it, and the helper ends only once the
// cut file is gone. Before, it was left in the settings folder in two
// Quits of three, for good. Ten rounds, since one can pass by chance.
func TestAQuitDuringTheDownloadLeavesNothingBehind(t *testing.T) {
	for round := 1; round <= 10; round++ {
		zip := bytes.Repeat([]byte("PK"), 1<<19)
		server := newFakeServer(t)
		server.shipZip(zip, zip)
		server.mu.Lock()
		server.stalled = make(chan struct{}, 1)
		server.mu.Unlock()
		store := pairedStore(t, server.URL)
		desk := newFakeDesktop()
		desk.updatesItself = true
		desk.ask.questions = []bool{true}
		done := make(chan error, 1)
		go func() { done <- Run(store, discardLog(), desk) }()
		<-desk.tray.running
		eventually(t, "the menu's line", func() bool {
			return slices.ContainsFunc(desk.tray.items(), func(item desktop.MenuItem) bool {
				return item.Label == "Update available ("+fetchedVersion+")"
			})
		})
		desk.tray.item(t, "Update available").Do()
		select {
		case <-server.stalled:
		case <-time.After(15 * time.Second):
			t.Fatal("the download never began")
		}
		desk.tray.Quit()
		select {
		case err := <-done:
			if err != nil {
				t.Fatalf("the helper stopped with %v", err)
			}
		case <-time.After(10 * time.Second):
			t.Fatal("the helper did not stop after Quit")
		}
		// Run has returned: main returns next, and the program ends.
		if left := downloadsLeft(t, store.Dir()); len(left) != 0 {
			t.Fatalf("round %d: %v was left as the helper ended", round, left)
		}
		if started, _ := desk.started(); len(started) != 0 {
			t.Errorf("round %d: a cut download was started", round)
		}
		// The person who quit is not told that the fetch failed.
		if desk.ask.count("error") != 0 {
			t.Errorf("round %d: an error was shown: %v", round, desk.ask.askedList())
		}
	}
}

// What a download the program could not wait for left, at a logout, a
// restart or a power cut, is removed as the helper next starts; nothing
// else removed it.
func TestACutDownloadIsRemovedAsTheHelperStarts(t *testing.T) {
	server := newFakeServer(t)
	store := pairedStore(t, server.URL)
	cut := filepath.Join(store.Dir(), "update-1.download")
	if err := os.WriteFile(cut, []byte("PK\x03\x04 half a helper"), 0o600); err != nil {
		t.Fatal(err)
	}

	start(t, store, newFakeDesktop())

	if left := downloadsLeft(t, store.Dir()); len(left) != 0 {
		t.Errorf("left %v", left)
	}
	if store.Key() == "" {
		t.Error("the pairing went with it")
	}
}

// The fetched file is the server's, in a folder only this person can
// read, and an empty folder is never one of the helper's.
func TestNothingFetchedIsLeftWhenTheServerRefuses(t *testing.T) {
	server := newFakeServer(t)
	server.shipZip([]byte("PK"), nil)
	server.rejecting = true
	store := pairedStore(t, server.URL)
	a := &App{store: store, log: discardLog(), desk: newFakeDesktop()}
	a.tray = a.desk.Tray()
	a.cfg, _ = store.Load()
	a.rebuildClient()
	if _, err := a.fetchUpdate(*server.shipped); err == nil {
		t.Fatal("a refused fetch gave a file")
	}
	if left := downloadsLeft(t, store.Dir()); len(left) != 0 {
		t.Errorf("left %v", left)
	}
	if _, err := os.Stat(store.Dir()); err != nil {
		t.Error(err)
	}
}
