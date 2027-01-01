//go:build linux

package linuxdesk

import (
	"bytes"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"
)

// lockedLog is the default logger's output for one test, safe from the
// goroutines that write it.
type lockedLog struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (l *lockedLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

func (l *lockedLog) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.String()
}

func capturedLog(t *testing.T) *lockedLog {
	t.Helper()
	out := &lockedLog{}
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(out, nil)))
	t.Cleanup(func() { slog.SetDefault(before) })
	return out
}

func waitForLog(t *testing.T, out *lockedLog, part string) string {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if text := out.String(); strings.Contains(text, part) {
			return text
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("never logged %q: %s", part, out.String())
	return ""
}

// The helper on the Linux test desktop, started from SSH, opened nothing
// when the Computers page was clicked for, and said nothing. An opener that
// fails is logged, with what it said and, with no screen, why.
func TestAnOpenerThatFailsIsLoggedWithWhatItSaid(t *testing.T) {
	out := capturedLog(t)
	t.Setenv("WAYLAND_DISPLAY", "")
	t.Setenv("DISPLAY", "")
	if err := openWith("http://server/computers", "sh", "-c", "echo 'Error: no DISPLAY environment variable specified' >&2; exit 4"); err != nil {
		t.Fatal(err)
	}
	text := waitForLog(t, out, "it did not open")
	for _, part := range []string{
		"what=http://server/computers", "program=sh", `error="exit status 4"`,
		"Error: no DISPLAY environment variable specified",
		"neither WAYLAND_DISPLAY nor DISPLAY is set",
	} {
		if !strings.Contains(text, part) {
			t.Errorf("no %q in %s", part, text)
		}
	}
}

func TestAnOpenerThatWorksIsNotLogged(t *testing.T) {
	out := capturedLog(t)
	if err := openWith("http://server/computers", "sh", "-c", "echo 'opening in an existing browser session' >&2"); err != nil {
		t.Fatal(err)
	}
	time.Sleep(saidWait + 300*time.Millisecond)
	if text := out.String(); text != "" {
		t.Errorf("logged %s", text)
	}
}

// A browser the opener starts keeps its error output open; the failure is
// still logged once the opener ends, not once the browser does.
func TestAFailureIsLoggedWhileWhatItStartedRuns(t *testing.T) {
	out := capturedLog(t)
	t.Setenv("DISPLAY", ":0")
	started := time.Now()
	if err := openWith("/a/folder", "sh", "-c", "sleep 3 >&2 & echo 'gio: not supported' >&2; exit 3"); err != nil {
		t.Fatal(err)
	}
	text := waitForLog(t, out, "it did not open")
	if took := time.Since(started); took > 2*time.Second {
		t.Errorf("logged after %s, waiting for what it started", took)
	}
	if !strings.Contains(text, "gio: not supported") || strings.Contains(text, "no_screen") {
		t.Errorf("logged %s", text)
	}
}

func TestOnlyTheFirstOfALongOutputIsKept(t *testing.T) {
	said := &saidBuffer{}
	long := strings.Repeat("x", saidKept+100)
	if n, err := said.Write([]byte(long)); n != len(long) || err != nil {
		t.Fatalf("took %d, %v", n, err)
	}
	if n, _ := said.Write([]byte("more")); n != 4 {
		t.Fatalf("took %d of more", n)
	}
	if len(said.String()) != saidKept {
		t.Errorf("kept %d bytes", len(said.String()))
	}
}

func TestAHelperWithNoScreenSaysSo(t *testing.T) {
	for _, c := range []struct {
		wayland, x string
		none       bool
	}{{"wayland-0", ":0", false}, {"wayland-0", "", false}, {"", ":0", false}, {"", "", true}} {
		t.Setenv("WAYLAND_DISPLAY", c.wayland)
		t.Setenv("DISPLAY", c.x)
		if got := NoScreen(); (got != "") != c.none {
			t.Errorf("WAYLAND_DISPLAY=%q DISPLAY=%q: %q", c.wayland, c.x, got)
		}
	}
}

// The opener on the test desktop did not fail: it waited, and was still
// waiting eleven minutes later. One that has not ended is logged too.
func TestAnOpenerThatHangsIsLogged(t *testing.T) {
	out := capturedLog(t)
	t.Setenv("WAYLAND_DISPLAY", "")
	t.Setenv("DISPLAY", "")
	slow := openerSlow
	openerSlow = 200 * time.Millisecond
	defer func() { openerSlow = slow }()
	if err := openWith("http://server/computers", "sleep", "2"); err != nil {
		t.Fatal(err)
	}
	text := waitForLog(t, out, "it has not opened yet")
	for _, part := range []string{"what=http://server/computers", "program=sleep", "waited=200ms", "neither WAYLAND_DISPLAY nor DISPLAY"} {
		if !strings.Contains(text, part) {
			t.Errorf("no %q in %s", part, text)
		}
	}
}

func TestAnOpenerThatEndsInTimeIsNotCalledSlow(t *testing.T) {
	out := capturedLog(t)
	slow := openerSlow
	openerSlow = 300 * time.Millisecond
	defer func() { openerSlow = slow }()
	if err := openWith("/a/folder", "true"); err != nil {
		t.Fatal(err)
	}
	time.Sleep(600 * time.Millisecond)
	if text := out.String(); text != "" {
		t.Errorf("logged %s", text)
	}
}

// A document that no program opens: xdg-open ends at once, and the user is
// told. One that an opener is still busy with counts as opened.
func TestADocumentNoProgramOpensIsAFailure(t *testing.T) {
	capturedLog(t)
	err := openedWith("/a/notes.md", "sh", "-c", "exit 4")
	if err == nil || !strings.Contains(err.Error(), "no program") || !strings.Contains(err.Error(), "exit status 4") {
		t.Errorf("%v", err)
	}
	if err := openedWith("/a/notes.md", "sh", "-c", "exit 0"); err != nil {
		t.Error(err)
	}
	if err := openedWith("/a/notes.md", "no-such-opener-here"); err == nil {
		t.Error("an opener that is not installed opened it")
	}
	started := time.Now()
	if err := openedWith("/a/notes.md", "sleep", "20"); err != nil || time.Since(started) < documentWait {
		t.Errorf("%v after %s", err, time.Since(started))
	}
}

func TestOnlyAFileIsOpenedAsADocument(t *testing.T) {
	for _, path := range []string{t.TempDir(), "/no/such/file.txt"} {
		if err := (Desktop{}).OpenDocument(path); err == nil {
			t.Errorf("%s was opened", path)
		}
	}
}
