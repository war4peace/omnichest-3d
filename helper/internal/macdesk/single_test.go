//go:build unix

package macdesk

import (
	"path/filepath"
	"testing"
	"time"
)

// TestOneCopyAtATime: the first copy holds the lock and a second is told
// one is running; the second asks the first to quit through the socket,
// and once the first lets go, nothing is running and the second can take
// the lock itself.
func TestOneCopyAtATime(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "settings")
	first, taken, err := claim(dir)
	if err != nil || taken || first == nil {
		t.Fatalf("the first claim: %v, taken %v", err, taken)
	}
	if _, taken, err := claim(dir); err != nil || !taken {
		t.Fatalf("a second claim was not refused: %v, taken %v", err, taken)
	}
	if !running(dir) {
		t.Fatal("no copy is seen running")
	}

	quitAsked := make(chan struct{})
	stop, err := listen(dir, func() {
		first.Release()
		close(quitAsked)
	})
	if err != nil {
		t.Fatal(err)
	}
	defer stop()
	if !askToQuit(dir) {
		t.Fatal("nobody was there to ask")
	}
	select {
	case <-quitAsked:
	case <-time.After(5 * time.Second):
		t.Fatal("the running copy was not asked to quit")
	}
	if !waitForExit(dir, 5*time.Second) {
		t.Fatal("the running copy is still seen")
	}
	if askToQuit(dir) {
		t.Error("a copy that ended was asked to quit")
	}
	second, taken, err := claim(dir)
	if err != nil || taken {
		t.Fatalf("the next copy could not take the lock: %v, taken %v", err, taken)
	}
	second.Release()
}

// TestATooLongSocketPathMovesToTheSystemsFolder: a Mac allows a socket a
// path of 103 bytes, and a long home folder name would pass it.
func TestATooLongSocketPathMovesToTheSystemsFolder(t *testing.T) {
	short := "/Users/jo/Library/Application Support/OmniChest 3D Helper"
	if got := socketPath(short); got != filepath.Join(short, socketName) {
		t.Errorf("socketPath(%q) = %s", short, got)
	}
	long := "/Users/a-person-with-a-really-quite-long-account-name/Library/Application Support/OmniChest 3D Helper"
	if got := socketPath(long); len(got) > socketLimit || filepath.Dir(got) == long {
		t.Errorf("socketPath(%q) = %s", long, got)
	}
}
